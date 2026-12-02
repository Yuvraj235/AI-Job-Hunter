# Scheduling and continuous operation

The job hunter runs in Docker (OrbStack) on your Mac. It does **not** need Claude Code or Codex to be open. It cannot run while the Mac is off or asleep.

## Primary: n8n (already active)

Workflow **YUVRAJ AI JOB HUNTER — Daily Discovery** in local n8n (<http://localhost:5678>), cron `0 8 * * 1-5` in `Asia/Kolkata`. Verified: it ran on 2 Dec 2026 at 08:00 IST. Steps: API health → safety preflight (refuses to run if any outbound switch is on) → `POST /api/v1/scan` → stats → summary.

The API adds every source in `DISCOVERY_DEFAULT_SOURCES` to the request, so the already-imported workflow uses the new sources without re-importing. To refresh the workflow definition anyway, import `n8n/workflows/daily-discovery.json` in the n8n editor and publish it.

## Recovery: launchd (optional, recommended)

n8n's cron skips runs missed while the Mac slept. launchd fires a missed calendar job when the Mac wakes. Install once:

```bash
.venv/bin/python scripts/launch_agent.py install-scheduler
```

It runs `/usr/bin/curl -X POST http://127.0.0.1:8000/api/v1/scan/scheduled` at 08:30 on weekdays (Mac local time, currently IST). The endpoint skips if a scan completed in the last 6 hours, so it never double-runs with n8n. It does not execute anything inside `~/Documents` (macOS blocks launchd from doing that). Logs: `~/Library/Logs/YuvrajAIJobHunter/discovery*.log`. Remove with `uninstall-scheduler`.

Optional wake for the run (needs your admin password): `sudo pmset repeat wakeorpoweron MTWRF 07:55:00`.

## Start / stop / restart / health

```bash
./scripts/start.sh                     # build and start api, dashboard, n8n
./scripts/stop.sh                      # stop containers (data stays in volumes)
LOCAL_UID=$(id -u) LOCAL_GID=$(id -g) docker compose up -d --build api dashboard   # restart after code changes
.venv/bin/python scripts/healthcheck.py   # API, safety switches, last/next run, sources, n8n, dashboard
.venv/bin/python scripts/launch_agent.py status
```

After a Mac restart: the LaunchAgent `com.yuvraj.ai-job-hunter` (installed) opens OrbStack at login; containers use `restart: unless-stopped` and come back on their own.

## Failure visibility

* Dashboard banner when the weekday 08:00 run is overdue (2 h grace), when scans or agent tasks failed, or when a source's recent success rate is below 50 %.
* `GET /api/v1/scheduler/status`, `GET /api/v1/sources/health`, the **Agents** and **Source health** tabs, and the workbook's Agent Logs sheet.
* `scan_failed` audit events record the error type.
