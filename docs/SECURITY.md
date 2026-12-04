# Security and privacy notes

## Outbound controls

| Setting | Default | Controls |
| --- | --- | --- |
| `DRY_RUN` | true | Blocks every external action |
| `AUTO_SUBMIT_ENABLED` | false | Employer application submission |
| `EMAIL_SEND_ENABLED` | false | Sending Gmail drafts |
| `CONTACT_FORM_SUBMIT_ENABLED` | false | Submitting employer contact/careers forms |
| `FOLLOW_UP_SEND_ENABLED` | false | Sending follow-ups (also needs email sending) |
| `OUTBOUND_APPROVAL_REQUIRED` | true | Per-item human approval bound to a hash of the exact content |
| `RELOCATION_ENABLED` | false | Relocation roles are ineligible (when true they only go to manual review) |
| `ENGLISH_ONLY` | true | Non-English postings and language requirements are held |
| Emergency stop | off | Dashboard toggle or `EMERGENCY_STOP=true`; blocks scans, preparation and all external actions |

All checks live in `job_hunter/permissions.py` (`PermissionGuard`). Research, draft preparation and local form pre-filling are separate actions from submission, email sending, follow-up sending and contact-form submission. The host-side form assistant asks the API for decisions and treats any error as a denial. Every external action counts toward the daily cap (`APPLICATIONS_PER_DAY`, max 100).

## Data handling

* CV, tailored CVs, evidence screenshots, tokens, database and workbook live in git-ignored `data/private/` or the private Docker volumes; files are created with mode 600, directories 700.
* `.env` is git-ignored; keep it `chmod 600`. `.env.example` contains no secrets.
* Gmail tokens: `PRIVATE_DATA_DIR/google/gmail-token.json`; scopes `gmail.compose` (+ `gmail.readonly` only if reply tracking is on). Errors never include tokens or response bodies.
* Agent task logs store a hash of the CV instead of a copy and truncate job descriptions.
* Services bind to `127.0.0.1` only. The CV is uploaded only to employer pages you approve (form assistant) or attached to your own Gmail drafts. No third-party model is used unless you set `LLM_PROVIDER`; even then only public company sentences and the job title are sent, never the CV.
* Website research honours robots.txt, uses public addresses only (no private/loopback hosts), follows redirects only within the same site, caps page size and count, and identifies itself with a descriptive User-Agent. Sources are used through documented APIs/feeds with attribution; Himalayas' `applicationLink` is shown unchanged as their terms require.
* Never automated: LinkedIn, Indeed, CAPTCHA/MFA, login walls, anti-bot evasion, unrelated forms, guessed email addresses.

## Known personal data in Git history

`job_hunter/resume_import.py` (from Phase 1, already in `main`) hard-codes the candidate's public LinkedIn/GitHub URLs and a LinkedIn headline. They are public profile facts, the repository has no remote, and nothing was pushed. Moving them to a private file would not remove them from history; see `PHASE2_REMAINING.md`.

## Backups and recovery

```bash
# consistent online backup of the live database
docker exec jobagent-api-1 python -c "import sqlite3; s=sqlite3.connect('/app/data/db/job_hunter.sqlite3'); d=sqlite3.connect('/tmp/b.sqlite3'); s.backup(d)"
docker cp jobagent-api-1:/tmp/b.sqlite3 data/private/backups/job_hunter-$(date +%Y%m%d-%H%M%S).sqlite3
chmod 600 data/private/backups/*.sqlite3
```

### Migration `20261204_04` (employer identity and email dispatch)

Additive only: it creates `employer_identity_links` and `email_dispatches` and their indexes; no existing table, column or row changes, and the new statuses `SENDING` / `SEND_UNCERTAIN` use the existing `applications.status` column. `alembic downgrade 20261202_03` drops just the two tables (losing only identity confirmations and dispatch history recorded after the upgrade). It has been tested on temporary databases only, not on the live one.

The API container runs `alembic upgrade head` on start (`scripts/container-entrypoint.sh`), so **rebuilding or restarting the API with this code migrates the live database**. Before that:

1. Take the online backup above and keep its file name.
2. Test the upgrade on a copy: copy the backup to a scratch path, run `DATABASE_URL=sqlite:///<copy> .venv/bin/alembic upgrade head`, check `alembic current` shows `20261204_04`, then `alembic downgrade 20261202_03` and `upgrade head` again on the copy.
3. Only then rebuild and start the API. To roll back, stop the API and restore the backup (below), or run the downgrade.

After the upgrade every employer is unverified until you confirm it (see `docs/APPLICATION_WORKFLOW.md`, "Employer identity"), so jobs and outreach wait in review until then. Emails approved before the upgrade are re-checked at send time and are refused unless their recipient belongs to a verified employer.

Backups taken during Phase 2: `data/private/backups/job_hunter-pre-phase2-20261202-131050.sqlite3` and `job_hunter-pre-deploy-20261202-134627.sqlite3`. Migration `20261202_03` is reversible (`alembic downgrade 20261202_02`; the only loss is that relocation vs. country rejections collapse into one value). To restore a backup, stop the API, copy the file into the `jobagent_jobhunter_db` volume as `job_hunter.sqlite3`, and start the API.
