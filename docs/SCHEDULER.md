# Scheduling and continuous operation

The job hunter runs in Docker (OrbStack) on your Mac. It does **not** need Claude Code or Codex to be open. It cannot run while the Mac is off or asleep.

## Primary: n8n (already active)

Workflow **YUVRAJ AI JOB HUNTER — Daily Discovery** in local n8n (<http://localhost:5678>), cron `0 8 * * 1-5` in `Asia/Kolkata`. Verified: it ran on 2 Dec 2026 at 08:00 IST. Steps: authenticated API status → safety preflight (refuses to run if any outbound switch is on) → `POST /api/v1/scan` → stats → summary.

The API adds every source in `DISCOVERY_DEFAULT_SOURCES` to the request, so the already-imported workflow uses the new sources without re-importing.

**The API now requires a credential**, so re-import the workflow once after deploying API authentication:

1. Create a service token on the host. It is printed once:
   ```bash
   docker compose exec api python -m job_hunter.auth create-token --name n8n --scopes read,pipeline
   ```
2. In n8n, open **Credentials → New → Header Auth** and name it exactly **Job Hunter API token**.
   * Name: `Authorization`
   * Value: `Bearer <token>`
3. Import `n8n/workflows/daily-discovery.json` and publish it. Its three HTTP nodes refer to that
   credential by name; the token is stored only in n8n's encrypted credential store, never in the
   workflow file.

The preflight reads the safety switches from the authenticated `GET /api/v1/system/status`. The
public `/api/v1/health` is now liveness only. A missing or revoked token makes the run fail at
the first node, so nothing is scanned.

## Recovery: launchd (optional, recommended)

n8n's cron skips runs missed while the Mac slept. launchd fires a missed calendar job when the Mac wakes. Install once:

```bash
docker compose exec api python -m job_hunter.auth create-token --name launchd-recovery --scopes pipeline
# save the printed token to a file only you can read, e.g. data/private/launchd.token (chmod 600)
.venv/bin/python scripts/launch_agent.py install-scheduler --token-file data/private/launchd.token
```

The token is written as a curl header file (mode 600) to
`~/Library/Application Support/YuvrajAIJobHunter/scheduler-auth.header`. The plist only names
that file, so the token is never in the plist or the process list. `uninstall-scheduler` deletes
the file; revoke the token too.

It runs `/usr/bin/curl -H @<header file> -X POST http://127.0.0.1:8000/api/v1/scan/scheduled` at 08:30 on weekdays (Mac local time, currently IST). The endpoint skips if a scan completed in the last 6 hours, so it never double-runs with n8n. It does not execute anything inside `~/Documents` (macOS blocks launchd from doing that). Logs: `~/Library/Logs/YuvrajAIJobHunter/discovery*.log`. Remove with `uninstall-scheduler`.

Optional wake for the run (needs your admin password): `sudo pmset repeat wakeorpoweron MTWRF 07:55:00`.

## Start / stop / restart / health

```bash
./scripts/start.sh                     # build and start api, dashboard, n8n
./scripts/stop.sh                      # stop containers (data stays in volumes)
LOCAL_UID=$(id -u) LOCAL_GID=$(id -g) docker compose up -d --build api dashboard   # restart after code changes (never migrates; see docs/DEPLOYMENT.md)
JOB_HUNTER_API_TOKEN=<read-scoped token> .venv/bin/python scripts/healthcheck.py   # API, safety switches, last/next run, sources, n8n, dashboard
.venv/bin/python scripts/launch_agent.py status
```

After a Mac restart: the LaunchAgent `com.yuvraj.ai-job-hunter` (installed) opens OrbStack at login; containers use `restart: unless-stopped` and come back on their own.

## Failure visibility

* Dashboard banner when the weekday 08:00 run is overdue (2 h grace), when scans or agent tasks failed, or when a source's recent success rate is below 50 %.
* `GET /api/v1/scheduler/status`, `GET /api/v1/sources/health`, the **Agents** and **Source health** tabs, and the workbook's Agent Logs sheet.
* `scan_failed` audit events record the error type.
