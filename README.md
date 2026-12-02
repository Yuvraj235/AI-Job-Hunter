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
6. In n8n, import `n8n/workflows/daily-discovery.json` from the workflow editor, then publish it. It discovers up to 100 unique listings per run on weekdays at 8:00 AM Asia/Kolkata and can also be run manually.

To start the local stack at login, run `.venv/bin/python scripts/launch_agent.py install` once. This installs a macOS LaunchAgent that opens OrbStack at login; the Compose services use Docker's `unless-stopped` restart policy to come back when OrbStack starts. Remove the LaunchAgent with `.venv/bin/python scripts/launch_agent.py uninstall`; stop the current containers with `scripts/stop.sh`.

The n8n workflow calls the local API over the Docker network. It does not require credentials and never applies to jobs or sends messages. Application packet preparation is capped at 20 per day by default and can be configured up to 100. Feed concurrency is bounded and transient errors use limited retries with backoff.

To add public company ATS boards, set `SOURCE_BOARDS_JSON` in the ignored `.env` file, for example:

```json
{"greenhouse":[{"slug":"company-board","company":"Company Name"}],"smartrecruiters":[{"slug":"company-slug","company":"Company Name"}],"workable":[{"slug":"workable-subdomain","company":"Company Name"}],"personio":[{"slug":"personio-account","company":"Company Name"}]}
```

Only board identifiers and company names belong here; do not add credentials. Workable uses its [documented public jobs endpoints](https://help.workable.com/hc/en-us/articles/115012771647-Using-the-Workable-API-to-create-a-careers-page), and Personio uses its [public XML postings feed](https://developer.personio.de/docs/retrieving-open-job-positions). Recruitee is not enabled because its Careers Site API requires a user token and the vendor says calls without it will be rejected starting 10 February 2027. Startup Jobs RSS attribution is retained in each listing. Hacker News entries link to the specific hiring comment, and the application URL stays empty until an employer destination is explicitly identified.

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

- Unit tests and Ruff checks pass.
- The local API, dashboard, and n8n containers have been started successfully; rebuild them after local code changes.
- Resume profile is imported locally. The location parser returns `Noida, India`.
- The latest scan processed 100 unique listings with no feed errors; the local database now holds 188 unique jobs. Startup Jobs and Hacker News returned 17 and 49 AI/ML-related listings; the scan cap is shared across feeds.
- n8n owner setup is complete. The weekday workflow is imported, published, and has completed a manual run through the local API.
- Status history is stored in the database and exposed in the job detail view and the existing 11-sheet workbook's Agent Logs sheet.
- The local OrbStack startup LaunchAgent is installed. Discovery runs only while the Mac and OrbStack are awake; this is not a hosted 24/7 service.

## Current limitations

- Company website research only runs when a source provides an explicit company URL. The current feeds do not provide enough verified company URLs, headcount or funding-stage evidence, so those company facts remain unknown and the startup count is zero.
- Gmail OAuth/draft creation and Playwright employer-form assistance are not connected. Outreach and application preparation remain local records; no messages, attachments, forms or applications are submitted.
- Wellfound, Y Combinator, JobPin, SeoulStart, Workable, Personio and Recruitee are not active sources. This build uses feeds and public ATS endpoints with no API keys; some omitted services need board-specific identifiers, accounts, credentials or access that the feeds do not expose.
- n8n Cloud is not used for this local workflow. The signed-in Cloud trial is separate; the published automation runs in self-hosted Community Edition on the Mac.

See [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md) for implementation and current status. The repository is local with an initial commit and no remote.
