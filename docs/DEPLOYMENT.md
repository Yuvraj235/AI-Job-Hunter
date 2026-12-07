# Deployment, migrations, backup and recovery

The database holds the candidate's private data and **security/audit history** (who verified
which employer, every send attempt with the exact message digest, API credentials). It is never
migrated implicitly, and no migration deletes that history.

## What changed (third Codex review)

* The API container no longer runs `alembic upgrade head` on every start.
  `scripts/container-entrypoint.sh` migrates only when `RUN_MIGRATIONS=1` is set, and only after
  `python -m job_hunter.db_backup` produced a verified backup.
* At start-up the API checks the schema (`job_hunter.database.init_db`):
  * An Alembic-managed database that is not at the revision the code needs (`SCHEMA_HEAD`)
    makes the API refuse to start, with a message. Nothing is created or altered.
  * An empty database (first run) is created and stamped at the head.
  * `init_db` no longer creates missing tables behind Alembic's back.
* Migrations `20261204_04`, `20261205_05` and `20261206_06` archive instead of drop. A downgrade
  renames their tables to `archived_<revision>_<table>`. The next upgrade restores them (forward
  recovery).

## What changed (fourth Codex review)

* `20261206_06` adds `email_dispatch_events`: append-only email hand-off evidence. It is
  committed before Gmail is called, and SQLite now runs with `synchronous=FULL`.
* Rolling back is rewritten (below). Code without API authentication (`main` 5cc8236 and every
  commit before 08fc5e6) must never serve requests on the real database. A downgrade must run
  with the newer code, which contains the migration being reverted.
* The API runs with `--no-proxy-headers`: the client address used for per-source login
  throttling is the TCP peer, never `X-Forwarded-For`.

## What changed (Phase B)

* `20261207_07` adds `posting_claims`, `application_attempts` and the append-only
  `application_attempt_events` (see [Migration impact](#migration-impact)). Purely additive.
* New switch `ASSISTED_SUBMIT_ENABLED` (default **false**). With the defaults the attempt ledger
  refuses every reservation, so the form assistant can only preview.
* The n8n workflow gained a funnel node and an `assistedSubmissionOff` preflight check:
  re-import it once ([SCHEDULER.md](SCHEDULER.md#re-importing-after-phase-b-decision-queue-and-funnel)).
  The existing n8n token keeps working.

## What changed (Phase B security remediation)

No schema change: still `20261207_07`.

* **The assistant browser can no longer send anything.** It runs behind a local egress proxy, in
  a context with service workers blocked and every request routed. The network is cut before any
  field is filled (see [SECURITY.md](SECURITY.md#form-assistant-network-isolation)). Assist mode
  now hands you an offline reference copy: you submit in your own browser.
* **Employer identity is re-validated live** at approval, at reservation and again at the
  hand-off. A packet whose employer identity expired, was revoked or changed is refused, and the
  dashboard no longer lists it as ready for submission.
* **The `20261207_07` downgrade refuses** whenever older code would silently lose duplicate
  prevention ([Rolling back Phase B](#rolling-back-phase-b)).

## Deploying new code (procedure)

Do every step yourself. Nothing here runs automatically.

1. **Resolve in-flight sends.** In the dashboard or with the API, check that no packet is
   `SENDING` or `SEND_UNCERTAIN`. Reconcile or resolve them first. From Phase B on, also resolve
   every application attempt that is handed off, awaiting your confirmation or uncertain
   (dashboard **Decision queue → Attempts**).
2. **Back up the live database** (online and consistent; the API may keep running):
   ```bash
   docker compose exec api python -m job_hunter.db_backup
   ```
   * The tool prints `Verified backup: /app/data/private/backups/job_hunter-<UTC time>-<revision>.sqlite3`.
   * The copy passed `PRAGMA integrity_check` and matches the source row counts.
   * The file has mode 600.
   * Keep the file name.
3. **Rehearse on a copy** on the host. Never point `DATABASE_URL` at the live file:
   ```bash
   docker compose cp api:/app/data/private/backups/<file> data/private/backups/<file>
   cp data/private/backups/<file> /tmp/rehearsal.sqlite3
   DATABASE_URL=sqlite:////tmp/rehearsal.sqlite3 .venv/bin/alembic upgrade head
   DATABASE_URL=sqlite:////tmp/rehearsal.sqlite3 .venv/bin/alembic current        # 20261207_07 (head)
   DATABASE_URL=sqlite:////tmp/rehearsal.sqlite3 .venv/bin/alembic downgrade 20261202_03
   DATABASE_URL=sqlite:////tmp/rehearsal.sqlite3 .venv/bin/alembic upgrade head    # history restored
   rm /tmp/rehearsal.sqlite3
   ```
4. **Migrate once, explicitly.** The entrypoint backs up again, then upgrades:
   ```bash
   RUN_MIGRATIONS=1 LOCAL_UID=$(id -u) LOCAL_GID=$(id -g) docker compose up -d --build api
   docker compose logs api | grep -E "Verified backup|Running upgrade"
   ```
5. **Return to the safe default** by recreating the API without the variable, so later restarts
   never migrate:
   ```bash
   LOCAL_UID=$(id -u) LOCAL_GID=$(id -g) docker compose up -d api dashboard
   ```
6. **Set up credentials** (first deployment of API authentication). See
   [SECURITY.md](SECURITY.md#api-authentication) for the full bootstrap:
   * the owner password;
   * the n8n token;
   * the launchd token, if you use the recovery scheduler.
7. **Re-import the n8n workflow** when `n8n/workflows/daily-discovery.json` changed (Phase B
   did): [SCHEDULER.md](SCHEDULER.md#re-importing-after-phase-b-decision-queue-and-funnel).

If step 4 fails, the API stays down and refuses to start on a half-migrated schema. Restore the
backup ([Restoring a backup](#restoring-a-backup)), or fix the cause and run step 4 again.

## Migration impact

| Revision | Change | Downgrade |
| --- | --- | --- |
| `20261204_04` | Adds `employer_identity_links` and `email_dispatches`. Both have CHECK constraints on kind, status, basis and dispatch state. Foreign keys use `ON DELETE RESTRICT`: the derived-board → parent link, and dispatch → application. A partial unique index allows one active dispatch per packet. | Renames both tables to `archived_20261204_04_*`. Refuses while any dispatch is reserved, dispatching or uncertain, or any packet is `SENDING`/`SEND_UNCERTAIN` (older code could not reconcile them). |
| `20261206_06` | Adds `email_dispatch_events` (append-only hand-off, outcome, recovery and resolution evidence). Two SQLite triggers refuse `UPDATE` and `DELETE`. A partial unique index allows one hand-off row per dispatch. A foreign key to the dispatch uses `ON DELETE RESTRICT`. No existing table, column or row changes. Older dispatches have no hand-off rows; any of them left `dispatching` becomes `SEND_UNCERTAIN` on recovery, never `APPROVED`. | Renames the table to `archived_20261206_06_email_dispatch_events`; the rows and their triggers are kept. Refuses while any dispatch is reserved, dispatching or uncertain, or any packet is `SENDING`/`SEND_UNCERTAIN`: 08fc5e6 recovers a `dispatching` row without a marker file as "not sent" (the double-send defect). |
| `20261207_07` | Adds `posting_claims` (one active claim per canonical posting and per packet, partial unique indexes), `application_attempts` (one active attempt per packet and per posting; CHECK constraints on the state and on a recorded hand-off time) and `application_attempt_events` (append-only; two SQLite triggers refuse `UPDATE` and `DELETE`). Foreign keys use `ON DELETE RESTRICT`. No existing table, column or row changes. Packets prepared by older code have no claim until they are prepared again or an attempt is reserved. | **Refuses, and changes nothing,** while the ledger holds anything older code cannot enforce: an attempt that is open or was ever handed off (including `submitted` and `not_submitted`), or an active posting claim ([Rolling back Phase B](#rolling-back-phase-b)). Otherwise renames the three tables to `archived_20261207_07_*`; rows and triggers are kept. |
| `20261205_05` | Adds `api_credentials` and `api_tokens`. Re-keys `company_key` in `company_research`, `contacts`, `contact_forms` and `ats_boards` with the collision-resistant key: `"A B"` ≠ `"AB"`. Each row's old key is stored in `company_key_migration_20261205_05`. A row whose new key would collide inside a unique constraint gets `<key>#<table>-<id>`; rows are never merged or dropped. | Restores every old key exactly. Renames the auth tables to `archived_20261205_05_*`. On re-upgrade, every restored session and ticket is revoked, so a rollback can never revive a login. |

* `20261204_04` was revised before release; it exists only on the unmerged
  `feature/p0-autonomy-hardening` branch. Any database migrated with its earlier draft must be
  restored from the backup taken before that upgrade. `20261205_05` detects that schema and
  refuses to run.
* After the upgrade, every employer is **unverified** until you confirm it, or until your board
  registry marks it `identity_verified`. Jobs and outreach wait in review until then.
* Employers whose name differs only by punctuation from a confirmed spelling need their own
  confirmation.

## Code versions and schema revisions

A schema revision and a code version are separate things. The API checks that the database is
exactly at its `SCHEMA_HEAD` before it starts (08fc5e6 and later). A downgrade only lets older
code *read* the database again. **It does not make the older code safe:** safety depends on
the code you start.

| Code | Schema it needs | API authentication | May it serve requests on the real database? |
| --- | --- | --- | --- |
| `main` 5cc8236 (Phase 2) | `20261202_03` | **None.** Any process that reaches port 8000, and any container on the compose network (n8n, dashboard), can read the private data and call every route. Its container also runs `alembic upgrade head` on every start. | **No, never.** |
| Branch commits before 08fc5e6 (b28c927, 8d1d759, 22f9219) | `20261204_04` | **None.** | **No, never.** |
| 08fc5e6 | `20261205_05` | Owner password and scoped tokens; global login lockout. | Yes, but only with `EMAIL_SEND_ENABLED=false`. Its crash recovery can resend an email whose marker file was lost. |
| dc86000 | `20261206_06` | Owner password and scoped tokens; per-source login throttling. | Yes. It has no attempt ledger and no posting dedup; its form assistant can still submit when `AUTO_SUBMIT_ENABLED=true` (keep it false). |
| This release (Phase B) | `20261207_07` | As dc86000; owner-only decision-queue routes. | Yes. |

## Rolling back

Rules for the whole procedure:

* **The API stays stopped or isolated** from the first step until code with authentication
  serves again. Isolated means:
  * n8n and the dashboard are stopped (they call the API);
  * only one-off commands run: `docker compose run --rm --no-deps api …`, which publishes no
    port.
* **Never start the API of code without authentication** on the real database, not even
  briefly to check something. That is `main` and every commit before 08fc5e6.
* **Reopen access only with authenticated code:** 08fc5e6 (send switch off) or later.
* **Run a downgrade with the newer code**, the code that contains the migration being reverted.
  Older code does not have that script, and Alembic cannot locate the revision.
* **Never delete** `archived_*` tables, backups or `PRIVATE_DATA_DIR/dispatch_handoff/` files.
  They are the security and send history.

### Stop conditions

Stop, and do not continue, if any of these holds:

1. A packet is `SENDING` or `SEND_UNCERTAIN`, or a dispatch is reserved, dispatching or
   uncertain. Reconcile or resolve it first; the downgrade also refuses.
2. The backup tool does not print `Verified backup:`.
3. `alembic current` does not show the revision you expect after a step.
4. `docker compose ps` shows `api`, `dashboard` or `n8n` running when they must be stopped.
5. The next step would start an API without authentication (see the table above).
6. A re-upgrade reports that both a table and its archive exist. That needs a manual decision.
7. After restoring a backup, `dispatch_handoff/` contains marker files. Resolve them first
   ([After restoring a backup](#after-restoring-a-backup)).
8. The application-attempt ledger holds anything older code cannot enforce. The `20261207_07`
   downgrade refuses: see [Rolling back Phase B](#rolling-back-phase-b).

### Rolling back Phase B

Code at `20261206_06` (dc86000) has no posting claims and no application-attempt ledger. A
downgrade below `20261207_07` would make it silently stop preventing duplicate applications.
So the downgrade **refuses, and changes nothing,** while the database holds any of these:

* an attempt that is reserved, handed off, awaiting your confirmation or uncertain;
* an attempt that was ever handed to you, including completed ones (`submitted`,
  `not_submitted`). The application may have reached the employer, and only the ledger
  records it;
* an active posting claim. Every official packet Phase B prepared holds one; it stops a
  second packet from being prepared for the same posting.

Only attempts cancelled or expired before any hand-off, and released claims, are archived. In
practice a downgrade is possible right after deploying Phase B, before it prepared an official
packet. After that, fix forward. Procedures A and B pass through this downgrade and refuse
under the same conditions.

**1. Decide on a copy.** Stop n8n, the dashboard and the API, and back up in a one-off
container (procedure A, steps 2 and 3). Then rehearse on a copy of that backup:
```bash
cp data/private/backups/<file> /tmp/phase-b-rehearsal.sqlite3
DATABASE_URL=sqlite:////tmp/phase-b-rehearsal.sqlite3 .venv/bin/alembic downgrade 20261206_06
DATABASE_URL=sqlite:////tmp/phase-b-rehearsal.sqlite3 .venv/bin/alembic current      # 20261206_06
DATABASE_URL=sqlite:////tmp/phase-b-rehearsal.sqlite3 .venv/bin/alembic upgrade head # archives restored
rm /tmp/phase-b-rehearsal.sqlite3
```
If the downgrade prints `Refusing to downgrade below 20261207_07`, go to step 2. If it
succeeds, go to step 3.

**2. When it refuses: fix forward.**

1. Make the system inert without touching the schema:
   * keep `DRY_RUN=true`, `ASSISTED_SUBMIT_ENABLED=false`, `AUTO_SUBMIT_ENABLED=false` and
     `EMAIL_SEND_ENABLED=false` in `.env`;
   * turn on the emergency stop (dashboard sidebar, or `POST /api/v1/safety/emergency-stop?enabled=true`);
   * keep n8n stopped.
2. Keep the database at `20261207_07`. Do not force the downgrade or edit the ledger tables.
   Do not restore an older backup over the live database either. Each would erase the records
   that prevent a duplicate application.
3. Fix the defect on this branch, or a later commit. Deploy it with
   [Deploying new code](#deploying-new-code-procedure), which takes a verified backup first.
   Turn the emergency stop off only after checking the dashboard.

**3. When the rehearsal succeeds: downgrade.**

1. Resolve in-flight sends (stop condition 1).
2. Downgrade the live database **with the current code**:
   ```bash
   LOCAL_UID=$(id -u) LOCAL_GID=$(id -g) docker compose run --rm --no-deps api alembic downgrade 20261206_06
   LOCAL_UID=$(id -u) LOCAL_GID=$(id -g) docker compose run --rm --no-deps api alembic current
   ```
   It must print `20261206_06`. If it refuses here (an attempt or claim appeared since the
   rehearsal), stop and follow step 2.
3. Keep `AUTO_SUBMIT_ENABLED=false` (dc86000's assistant has a submit path). Check out dc86000,
   build, start the API and dashboard, and import dc86000's `n8n/workflows/daily-discovery.json`
   before starting n8n (the Phase B workflow calls `/api/v1/funnel`, which dc86000 lacks).

The `archived_20261207_07_*` tables stay in the database; deploying Phase B again restores them.

### Procedure A: back to 08fc5e6, schema `20261205_05`

1. Resolve in-flight sends (stop condition 1).
2. Stop everything that talks to the API:
   ```bash
   docker compose stop n8n dashboard api
   docker compose ps
   ```
3. Back up, in a one-off container that publishes no port:
   ```bash
   LOCAL_UID=$(id -u) LOCAL_GID=$(id -g) docker compose run --rm --no-deps api python -m job_hunter.db_backup
   ```
4. Rehearse on a copy of that backup
   ([Rehearse the rollback on a copy](#rehearse-the-rollback-on-a-copy-tested)).
5. Downgrade the live database **with the current code** (the image you are rolling back from):
   ```bash
   LOCAL_UID=$(id -u) LOCAL_GID=$(id -g) docker compose run --rm --no-deps api alembic downgrade 20261205_05
   LOCAL_UID=$(id -u) LOCAL_GID=$(id -g) docker compose run --rm --no-deps api alembic current
   ```
   It must print `20261205_05` (stop condition 3).
6. In `.env`, set `EMAIL_SEND_ENABLED=false`; it is the default. 08fc5e6 has the double-send
   defect in its crash recovery.
7. Check out 08fc5e6, build it, then start the API and the dashboard. The API refuses to start
   unless the schema is `20261205_05`.
   ```bash
   git checkout 08fc5e6
   LOCAL_UID=$(id -u) LOCAL_GID=$(id -g) docker compose up -d --build api dashboard
   ```
8. Sign in, check the dashboard, then start n8n last.

The `archived_20261206_06_email_dispatch_events` table stays in the database. Deploying this
release again restores it ([Forward recovery](#forward-recovery)).

### Procedure B (exceptional): back to `main` 5cc8236, schema `20261202_03`

Use this only if you must run the Phase 2 code, and never as a running service.

1. Do steps 1 to 4 of procedure A.
2. Downgrade with the current code: `… docker compose run --rm --no-deps api alembic downgrade 20261202_03`.
   `alembic current` must print `20261202_03`.
3. **Do not** run `docker compose up` with `main`. Its compose file publishes port 8000, starts
   the API without authentication, and lets n8n and the dashboard call it.
4. If you need `main`'s code for something, use one-off commands only, with n8n and the
   dashboard stopped:
   `docker compose run --rm --no-deps api python -m …`.
5. To serve again, go forward: deploy authenticated code (this release, or 08fc5e6 with the
   send switch off) and upgrade ([Deploying new code](#deploying-new-code-procedure), step 4).

### Restoring a backup

1. Stop n8n, the dashboard and the API (`docker compose stop n8n dashboard api`).
2. Copy the backup into the database volume as `job_hunter.sqlite3`.
3. Delete any `job_hunter.sqlite3-wal` and `-shm` files next to it.
4. The backup's revision is in its file name. Never start older code to match it. Instead,
   upgrade the restored database with the code you run, which takes another verified backup
   first ([Deploying new code](#deploying-new-code-procedure), step 4).
5. A backup from before 08fc5e6 has no credentials. Set the owner password before starting
   the dashboard ([SECURITY.md](SECURITY.md#api-authentication)).
   Restoring is for disaster recovery (a corrupt or lost database), never a way around a refused
   downgrade. From Phase B on, a backup taken before your latest attempts has no record of them.
   Before approving anything, check your email and the employer portals for applications
   submitted after the backup's timestamp, and dismiss those packets.
6. Follow [After restoring a backup](#after-restoring-a-backup) before sending anything.

#### After restoring a backup

The restored database does not know about emails handed to Gmail after the backup was taken.
Marker files in `PRIVATE_DATA_DIR/dispatch_handoff/` survive the restore and block sends.

* Each `*.handoff` file the database does not know blocks sends to its packet: the API answers
  409, "not in the database". A file that cannot be read blocks every send.
* For each file, read its `application_id` and `rfc822_message_id`. Search Gmail's Sent mail for
  `rfc822msgid:<message id without angle brackets>`.
* **Sent:** withdraw that packet so it is never sent again. Then move the file into
  `dispatch_handoff/resolved/`.
* **Not sent:** move the file into `dispatch_handoff/resolved/`. The packet needs its usual
  review and approval.
* Marker files can be lost too. Also check Sent mail for anything sent after the backup's
  timestamp, and withdraw those packets.

### Rehearse the rollback on a copy (tested)

Run this on the host against a copy of the backup, never against the live file:

```bash
cp data/private/backups/<file> /tmp/rollback-rehearsal.sqlite3
DATABASE_URL=sqlite:////tmp/rollback-rehearsal.sqlite3 .venv/bin/alembic upgrade head
DATABASE_URL=sqlite:////tmp/rollback-rehearsal.sqlite3 .venv/bin/alembic current
DATABASE_URL=sqlite:////tmp/rollback-rehearsal.sqlite3 .venv/bin/alembic downgrade 20261205_05
DATABASE_URL=sqlite:////tmp/rollback-rehearsal.sqlite3 .venv/bin/alembic current
DATABASE_URL=sqlite:////tmp/rollback-rehearsal.sqlite3 .venv/bin/alembic upgrade head
rm /tmp/rollback-rehearsal.sqlite3
```

`tests/test_migration_history.py::test_the_documented_rollback_rehearsal_runs_as_written` runs
these exact `alembic` lines against a temporary database that holds send history and hand-off
evidence. It checks each revision, the archive, and that nothing is lost. The test suite does
not run the Docker commands.

### Forward recovery

After a rollback, deploy the newer code again with [Deploying new code](#deploying-new-code-procedure),
step 4. The upgrade renames the archives back. If both an archive and a live table exist, it
stops for a manual decision instead of choosing for you.

## Backups

* `python -m job_hunter.db_backup [--dest DIR]` writes to `PRIVATE_DATA_DIR/backups`. It never
  overwrites a backup and exits non-zero if verification fails.
* Backups contain the CV-derived profile, contacts, credentials' hashes and send history.
  * Keep them in `data/private/` or the private volume, mode 600.
  * Never commit, sync or share them.
* Older backups from Phase 2 are listed in [SECURITY.md](SECURITY.md#backups-and-recovery).
