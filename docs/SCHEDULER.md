# Scheduling and continuous operation

The job hunter runs in Docker (OrbStack) on your Mac. It does **not** need Claude Code or Codex to be open. It cannot run while the Mac is off or asleep.

## Primary: n8n (already active)

Workflow **YUVRAJ AI JOB HUNTER — Daily Discovery** in local n8n (<http://localhost:5678>), cron `0 8 * * 1-5` in `Asia/Kolkata`. Verified: it ran on 2 Dec 2026 at 08:00 IST. Steps: authenticated API status → safety preflight (refuses to run if any outbound switch is on, including `ASSISTED_SUBMIT_ENABLED`) → `POST /api/v1/scan` → stats → decision funnel (`GET /api/v1/funnel?days=1`) → summary. n8n only schedules and reports: every eligibility, identity, packet and ledger decision is made by the API, and the summary points you to the dashboard **Decision queue**.

The API adds every source in `DISCOVERY_DEFAULT_SOURCES` to the request, so the already-imported workflow uses the new sources without re-importing.

**The API now requires a credential**, so re-import the workflow once after deploying API authentication:

1. Create a service token on the host. It is printed once:
   ```bash
   docker compose exec api python -m job_hunter.auth create-token --name n8n --scopes read,pipeline
   ```
2. In n8n, open **Credentials → New → Header Auth** and name it exactly **Job Hunter API token**.
   * Name: `Authorization`
   * Value: `Bearer <token>`
3. Import `n8n/workflows/daily-discovery.json` and publish it. Its four HTTP nodes refer to that
   credential by name; the token is stored only in n8n's encrypted credential store, never in the
   workflow file.

The preflight reads the safety switches from the authenticated `GET /api/v1/system/status`. The
public `/api/v1/health` is now liveness only. A missing or revoked token makes the run fail at
the first node, so nothing is scanned.

### Re-importing after Phase B (decision queue and funnel)

The Phase B workflow adds the **Read decision funnel** node and the `assistedSubmissionOff`
preflight check. The existing credential keeps working; no new token or scope is needed (the
funnel route needs `read`, which the n8n token already has).

1. In n8n, open **YUVRAJ AI JOB HUNTER — Daily Discovery** and deactivate it.
2. **⋯ → Import from File…** and choose `n8n/workflows/daily-discovery.json`, replacing the
   workflow (same name and ID).
3. Open each HTTP node (four) and check that **Credential for Header Auth** shows
   **Job Hunter API token**. If n8n shows "Credential not found", select it from the list: an
   import maps credentials by name, and a renamed credential is not matched.
4. Save, run it once with **Run manually**, and check the last node's output: `preflight.status`
   is `passed`, `safety.assisted_submit_enabled` is `false`, and `waiting_for_owner` shows the
   decision-queue counts.
5. Activate the workflow again.

The token never needs the owner-only scopes. The workflow only calls `GET /system/status`,
`POST /scan`, `GET /stats` and `GET /funnel` (`read` and `pipeline`); the tests assert that every
HTTP node maps to a non-owner scope in `ROUTE_POLICY`. A token with more scopes than
`read,pipeline` is not needed: rotate it if you created one.

### Supervisor, inbox and shadow verification, digest, error alerts (2026-12-14)

Four more exports in `n8n/workflows/`, all using the same `Job Hunter API token` credential and
only service-token routes (tested):

| Workflow | Schedule (IST) | What it does |
|---|---|---|
| `shadow-verification.json` | weekdays 09:00 | Preflight (every outbound switch off), read-only inbox sync, verify prepared packets in **shadow mode**, read the exit-criteria report |
| `supervisor.json` | hourly at :05 | Circuit breakers (may turn the emergency stop **on**, never off), per-agent health |
| `daily-digest.json` | daily 19:00 | Saves `PRIVATE_DATA_DIR/reports/digest-YYYY-MM-DD.md` (nothing is emailed) |
| `error-alerts.json` | on any workflow failure | Reports the failed workflow and node to the supervisor |

Every workflow (including `daily-discovery.json`) names `error-alerts.json` as its error workflow.
Import the error workflow first so its id matches. Importing is a deploy step: back up the
database first (see DEPLOYMENT.md).

## Recovery: launchd (optional, recommended)

n8n's cron skips runs missed while the Mac slept, and does not make them up. The launchd
catch-up job does. Install once:

```bash
docker compose exec api python -m job_hunter.auth create-token --name launchd-recovery --scopes pipeline
# save the printed token to a file only you can read, e.g. data/private/launchd.token (chmod 600)
.venv/bin/python scripts/launch_agent.py install-scheduler --token-file data/private/launchd.token
```

The token is written as a curl header file (mode 600) to
`~/Library/Application Support/YuvrajAIJobHunter/scheduler-auth.header`. The plist only names
that file, so the token is never in the plist or the process list. `uninstall-scheduler` deletes
the file; revoke the token too. An older deployment whose API has no sign-in yet uses
`install-scheduler --no-auth` instead, which stores no credential.

**What it does.** The installer copies `scripts/launchd/scan-catchup.sh` to
`~/Library/Application Support/YuvrajAIJobHunter/` (macOS blocks launchd from running files
inside `~/Documents`). launchd starts it at 08:30 on weekdays (Mac local time, currently IST),
every 30 minutes, and at login. The script:

* does nothing on weekends, before 08:15 (n8n's 08:00 run goes first), after 23:00, or once
  today's scan is done or stopped;
* checks `GET /api/v1/health` with a 10-second limit. If the Mac woke only briefly ("dark wake")
  or Docker is not running, it simply tries again 30 minutes later instead of hanging;
* calls `POST /api/v1/scan/scheduled`, asking it to skip when any scan completed since 07:00
  today, so it never double-runs with n8n.

**Notifications** (macOS, fixed text, each at most once a day):

| When | Notification |
| --- | --- |
| It ran a missed scan | "Today's 08:00 job scan had not run (the Mac was probably asleep), so it ran at HH:MM." |
| The scan failed 3 times | "Today's job scan failed 3 times. Open the dashboard (Agents and Source health tabs)." |
| The app is still not responding at 12:00 | "Today's job scan has not run: the Job Hunter app is not responding. Open OrbStack (Docker) and check it." |
| The API refused the token (401/403) | "No job scan today: the scheduler's API token was refused…" — create a new token and reinstall |
| The header file is missing | "No job scan today: the scheduler's API credential file is missing…" — reinstall |
| The emergency stop is on (423) | "No job scan today: the emergency stop is on." |

Nothing is shown when n8n's run already happened. Today's progress is in
`~/Library/Application Support/YuvrajAIJobHunter/catchup.state`; logs are in
`~/Library/Logs/YuvrajAIJobHunter/catchup*.log`. Remove everything with `uninstall-scheduler`.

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
