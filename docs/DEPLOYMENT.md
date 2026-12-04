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
* Migrations `20261204_04` and `20261205_05` archive instead of drop. A downgrade renames their
  tables to `archived_<revision>_<table>`. The next upgrade restores them (forward recovery).

## Deploying new code (procedure)

Do every step yourself. Nothing here runs automatically.

1. **Resolve in-flight sends.** In the dashboard or with the API, check that no packet is
   `SENDING` or `SEND_UNCERTAIN`. Reconcile or resolve them first.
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
   DATABASE_URL=sqlite:////tmp/rehearsal.sqlite3 .venv/bin/alembic current        # 20261205_05 (head)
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

If step 4 fails, the API stays down and refuses to start on a half-migrated schema. Restore the
backup (below), or fix the cause and run step 4 again.

## Migration impact

| Revision | Change | Downgrade |
| --- | --- | --- |
| `20261204_04` | Adds `employer_identity_links` and `email_dispatches`. Both have CHECK constraints on kind, status, basis and dispatch state. Foreign keys use `ON DELETE RESTRICT`: the derived-board → parent link, and dispatch → application. A partial unique index allows one active dispatch per packet. | Renames both tables to `archived_20261204_04_*`. Refuses while any dispatch is reserved, dispatching or uncertain, or any packet is `SENDING`/`SEND_UNCERTAIN` (older code could not reconcile them). |
| `20261205_05` | Adds `api_credentials` and `api_tokens`. Re-keys `company_key` in `company_research`, `contacts`, `contact_forms` and `ats_boards` with the collision-resistant key: `"A B"` ≠ `"AB"`. Each row's old key is stored in `company_key_migration_20261205_05`. A row whose new key would collide inside a unique constraint gets `<key>#<table>-<id>`; rows are never merged or dropped. | Restores every old key exactly. Renames the auth tables to `archived_20261205_05_*`. On re-upgrade, every restored session and ticket is revoked, so a rollback can never revive a login. |

* `20261204_04` was revised before release; it exists only on the unmerged
  `feature/p0-autonomy-hardening` branch. Any database migrated with its earlier draft must be
  restored from the backup taken before that upgrade. `20261205_05` detects that schema and
  refuses to run.
* After the upgrade, every employer is **unverified** until you confirm it, or until your board
  registry marks it `identity_verified`. Jobs and outreach wait in review until then.
* Employers whose name differs only by punctuation from a confirmed spelling need their own
  confirmation.

## Rolling back

* **Preferred: restore the backup.**
  1. Stop the API: `docker compose stop api dashboard`.
  2. Copy the backup into the database volume as `job_hunter.sqlite3`.
  3. Delete any `job_hunter.sqlite3-wal` and `-shm` files next to it.
  4. Start the code version that matches the backup's revision. The revision is in the file name.
* **Schema rollback** (keeps data written since the upgrade):
  1. Stop the API.
  2. Run `alembic downgrade <revision>` inside a one-off container with the old code.
  3. The archived tables stay in the database. Do not delete them: they are the audit history,
     and the next upgrade restores them.
* **Forward recovery** after a rollback: deploy the newer code again with step 4 above. The
  upgrade renames the archives back. If both an archive and a live table exist, it stops for a
  manual decision instead of choosing for you.

## Backups

* `python -m job_hunter.db_backup [--dest DIR]` writes to `PRIVATE_DATA_DIR/backups`. It never
  overwrites a backup and exits non-zero if verification fails.
* Backups contain the CV-derived profile, contacts, credentials' hashes and send history.
  * Keep them in `data/private/` or the private volume, mode 600.
  * Never commit, sync or share them.
* Older backups from Phase 2 are listed in [SECURITY.md](SECURITY.md#backups-and-recovery).
