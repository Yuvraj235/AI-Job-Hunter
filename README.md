# YUVRAJ AI JOB HUNTER

Local-first job discovery and research with a FastAPI service, Streamlit dashboard, SQLite storage, and self-hosted n8n Community Edition.

## Safety defaults

- Job discovery reads public feeds only. LinkedIn and Indeed are explicitly blocked.
- Applying, sending email, contact-form submission, and follow-up sending remain disabled.
- A role must have clear evidence that it accepts candidates in India to pass eligibility. Unclear roles stay in review.
- The original resume stays in ignored host storage at `data/private/resumes/`. The app stores its imported copy and database in separate local Docker volumes.
- Services bind to `127.0.0.1`; they are not published to the network.

## Free local stack

- n8n Community Edition, self-hosted at `http://localhost:5678`.
- FastAPI at `http://localhost:8000` and API docs at `/docs`.
- Streamlit dashboard at `http://localhost:8501`.
- Local SQLite and XLSX reporting.
- Public Startup Jobs RSS, Hacker News hiring comments, Jobicy, Remotive, and Arbeitnow feeds. Optional Greenhouse, Lever, Ashby, SmartRecruiters, Workable, and Personio boards can be configured without paid services.
- Matching is deterministic and does not require a model API. Ollama integration is not active yet.

No n8n Cloud subscription or paid API is required. Gmail/Google Drive are not connected; reports stay local.

## Start the app

1. Start OrbStack or Docker Desktop.
2. Create the local Python environment for resume import: `python3.13 -m venv .venv && .venv/bin/pip install -e '.[dev]'`.
3. Run `./scripts/start.sh`. It creates the ignored `.env` from `.env.example` when needed and builds the local services.
4. Run `.venv/bin/python scripts/import_resume.py`. This sends the local resume to the local API only.
5. Open `http://localhost:8501` for the dashboard, or `http://localhost:8000/docs` for the API.
6. In n8n, import `n8n/workflows/daily-discovery.json` from the workflow editor, then publish it. The workflow checks local API health and every outbound safety control, runs discovery for up to 100 unique public listings, reads the updated dashboard metrics, and returns a compact execution summary. It runs weekdays at 8:00 AM Asia/Kolkata and can also be run manually.

To start the local stack at login, run `.venv/bin/python scripts/launch_agent.py install` once. This installs a macOS LaunchAgent that opens OrbStack at login; the Compose services use Docker's `unless-stopped` restart policy to come back when OrbStack starts. Remove the LaunchAgent with `.venv/bin/python scripts/launch_agent.py uninstall`; stop the current containers with `scripts/stop.sh`.

The n8n workflow calls the local API over the Docker network. Its safety preflight stops the run if the profile is missing, the emergency stop is active, dry-run is off, or any application/email/contact-form/LinkedIn/Indeed control is enabled. The workflow does not submit applications or send messages. Application packet preparation is capped at 20 per day by default and can be configured up to 100. Feed concurrency is bounded and transient errors use limited retries with backoff.

The dashboard's Applications & outreach tab is the local review queue. Open a prepared packet or outreach draft, inspect its employer link and evidence, then mark it reviewed or dismiss it. Those buttons only record a local decision and audit event; they do not authorize or trigger an external action. A job enters the application preparation queue only after confirmed India eligibility, a QA pass, and a score of at least `MIN_APPLICATION_SCORE` (70 by default).

### Optional Gmail draft setup

Gmail drafts are created only after an outreach draft is marked reviewed and the user clicks **Create Gmail draft (unsent)**. The app attaches the imported original resume, stores the returned draft ID privately, and has no Gmail send endpoint. It requests Google's `gmail.compose` scope because the Gmail API requires it for `drafts.create`; the app uses this grant only for draft creation. Gmail draft creation uses the [Gmail drafts API](https://developers.google.com/workspace/gmail/api/guides/drafts) and Google’s [OAuth web-server flow](https://developers.google.com/identity/protocols/oauth2/web-server), with one-time state validation and an offline refresh token stored under the ignored private data directory.

To connect it:

1. In Google Cloud, create a project and enable the Gmail API.
2. Configure Google Auth Platform for personal use or add your account as a test user, then create a **Web application** OAuth client.
3. Add this exact authorized redirect URI: `http://localhost:8000/api/v1/gmail/callback`.
4. Add the client ID and secret to `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` in the ignored `.env`, then restart with `docker compose up -d --build api dashboard`.
5. In the dashboard's Applications & outreach tab, connect Gmail. Review an individual local draft before copying it into Gmail; it will remain unsent.

Google documents that refresh tokens for external OAuth apps left in Testing expire after seven days, so choose personal mode where available or expect to reconnect after testing-token expiry ([Google OAuth token lifetimes](https://developers.google.com/identity/protocols/oauth2)).

To add public company ATS boards, set `SOURCE_BOARDS_JSON` in the ignored `.env` file, for example:

```json
{"greenhouse":[{"slug":"company-board","company":"Company Name","company_url":"https://www.company.example"}],"smartrecruiters":[{"slug":"company-slug","company":"Company Name","company_url":"https://www.company.example"}],"workable":[{"slug":"workable-subdomain","company":"Company Name","company_url":"https://www.company.example"}],"personio":[{"slug":"personio-account","company":"Company Name","company_url":"https://www.company.example"}]}
```

Only verified board identifiers, company names, and the company's actual official website URL belong here; do not add credentials. `company_url` lets the bounded research agent check robots.txt and inspect the official site. Workable uses its [documented public jobs endpoints](https://help.workable.com/hc/en-us/articles/115012771647-Using-the-Workable-API-to-create-a-careers-page), and Personio uses its [public XML postings feed](https://developer.personio.de/docs/retrieving-open-job-positions). Recruitee is not enabled because its Careers Site API requires a user token and the vendor says calls without it will be rejected starting 10 February 2027. Startup Jobs RSS attribution is retained in each listing. Hacker News entries link to the specific hiring comment, and the application URL stays empty until an employer destination is explicitly identified.

## Local development

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
cp .env.example .env
uvicorn job_hunter.api:app --reload
```

In a second terminal, run `streamlit run job_hunter/dashboard.py`.

## Current verification

- 39 unit tests and Ruff checks pass, including employer-link validation, bounded company-site research, audited local review, Gmail OAuth state/MIME and reviewed-attachment gates, and the n8n workflow contract.
- The local API, dashboard, and n8n containers have been started successfully; rebuild them after local code changes.
- Resume profile is imported locally. The location parser returns `Noida, India`.
- The local database holds 252 unique jobs, 14 investigated companies, 1 startup classified from explicit evidence, and 2 confirmed eligible opportunities. Both eligible jobs are under the 70-point preparation threshold, so none is currently in the prepared application queue. The latest full-source run reported no feed errors.
- n8n owner setup is complete. The published weekday workflow has manual and weekday schedule triggers, API health, a safety preflight, a public-source scan, live metrics, and a run summary. Its latest manual execution succeeded in 11.96 seconds.
- Status history is stored in the database and exposed in the job detail view and the existing 11-sheet workbook's Agent Logs sheet.
- The local OrbStack startup LaunchAgent is installed. Discovery runs only while the Mac and OrbStack are awake; this is not a hosted 24/7 service.

## Current limitations

- Company website research checks robots.txt and, when a verified official URL is provided, inspects up to three relevant same-origin pages after the homepage. The Hacker News adapter captures explicit employer hiring links only when the host matches the employer name and is not a known job board or ATS. Research records evidence for products, team, open jobs, India eligibility, employee counts, funding stage and recruiting contacts. The latest database contains 14 investigated companies; unsupported headcount and funding claims remain unknown.
- Gmail OAuth draft creation is implemented but not connected because no Google OAuth client is configured yet. Playwright employer-form assistance is not implemented. The app has no message-send, form-submit or application-submit function.
- Wellfound, Y Combinator, JobPin, SeoulStart, Workable, Personio and Recruitee are not active sources. This build uses feeds and public ATS endpoints with no API keys; some omitted services need board-specific identifiers, accounts, credentials or access that the feeds do not expose.
- n8n Cloud is not connected to this local API. The published automation runs in self-hosted Community Edition on the Mac; a Cloud workflow needs a reachable API endpoint and its own connection setup.

See [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md) for implementation and current status. The repository is local and has no remote configured.
