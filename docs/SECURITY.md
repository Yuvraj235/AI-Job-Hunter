# Security and privacy notes

## Outbound controls

| Setting | Default | Controls |
| --- | --- | --- |
| `DRY_RUN` | true | Blocks every external action |
| `AUTO_SUBMIT_ENABLED` | false | Employer application submission |
| `ASSISTED_SUBMIT_ENABLED` | false | Reserving an owner-assisted attempt: the form assistant fills an offline reference copy of an approved packet and hands the attempt to you. **Its browser cannot send anything**; you submit in your own browser, and only your dashboard confirmation records a submission |
| `EMAIL_SEND_ENABLED` | false | Sending approved emails (the app's own validated message; the Gmail draft is a preview) |
| `CONTACT_FORM_SUBMIT_ENABLED` | false | Submitting employer contact/careers forms |
| `FOLLOW_UP_SEND_ENABLED` | false | Sending follow-ups (also needs email sending) |
| `OUTBOUND_APPROVAL_REQUIRED` | true | Per-item human approval bound to a hash of the exact content |
| `RELOCATION_ENABLED` | false | Relocation roles are ineligible (when true they only go to manual review) |
| `ENGLISH_ONLY` | true | Non-English postings and language requirements are held |
| Emergency stop | off | Dashboard toggle or `EMERGENCY_STOP=true`; blocks scans, preparation and all external actions |

All checks live in `job_hunter/permissions.py` (`PermissionGuard`). Research, draft preparation and local form pre-filling are separate actions from submission, email sending, follow-up sending and contact-form submission. The host-side form assistant asks the API for decisions and treats any error as a denial. Every external action counts toward the daily cap (`APPLICATIONS_PER_DAY`, max 100).

### Form assistant network isolation

A disabled Submit button proves nothing. Page JavaScript, input handlers, timers, workers,
service workers, prefetches and redirects can all send requests on their own. The assistant
browser is therefore cut off below the page (`job_hunter/browser/network_guard.py`), by
three independent layers:

1. **Egress proxy.** Chromium runs with every connection, loopback included, forced through a
   proxy owned by the assistant process. It forwards only:
   * plain-HTTP GET/HEAD requests with no body and no upgrade, one request per connection;
   * HTTPS tunnels to port 443 of public addresses. The proxy resolves the host and pins the
     address.

   Private and local destinations, LinkedIn and Indeed are refused. QUIC, DNS prefetch,
   hyperlink pings and non-proxied WebRTC UDP are disabled.
2. **Browser context.** Service workers and downloads are blocked. Every request of every
   page, frame and dedicated worker is routed: GET/HEAD only, and a main-page navigation only
   for the initial load. WebSockets are closed and pop-ups are closed. Shared workers, WebRTC
   and WebTransport are removed from every page.
3. **The freeze.** After the page has loaded, and **before** anything is read, typed, selected
   or uploaded:
   * the proxy aborts every open connection and tunnel and refuses every new one;
   * the context refuses every request (a blocked navigation is answered locally with
     `204 No Content`, so the page stays put);
   * offline emulation is switched on.

From then on nothing leaves the browser, not even a click on Submit by you. The final
submission is your deliberate action in your own browser. A narrowly scoped "allow only the
final submit" window was rejected: the request a click causes is made by page JavaScript.
Uploads, bot checks and timers can fire in the same moment, so no rule can tell them apart
reliably.

`tests/test_browser_network_isolation.py` drives a hostile local page that tries to send the
candidate's data in every way a page can. That includes fetch/XHR POST/PUT/GET, beacons,
images, CSS, scripts, iframes, prefetch and speculation rules, EventSource, WebSockets,
dedicated/shared/service workers, pop-ups, redirects, meta refresh, pings, native and scripted
form submission and WebRTC. The attempts come from:

* load, `input`/`change` handlers and `setTimeout` chains;
* the CV upload and the submit handler;
* the moments immediately before and after the hand-off.

The fixture server must receive only the initial page load, and no byte of candidate data. A
control test proves the same page leaks through an unprotected browser.

**Residual limits.** Before the freeze, while the employer's page loads, the browser holds no
candidate data. Within an HTTPS tunnel the proxy cannot see methods; requests from page code
are still limited to GET/HEAD by the context router. A shared worker that escaped the
init-script removal could still write during that load window; it is cut off at the freeze.

## API authentication

**Loopback binding is not authentication.** The API is published on `127.0.0.1:8000` only, but
any local process, any container on the `hunter` network, and any web page you open can reach
it: directly, or through DNS rebinding. Every route therefore needs a credential, except
liveness, login and the two Gmail OAuth browser hops. Every route is also authorized per action
(`job_hunter/auth.py`, `ROUTE_POLICY`). A route missing from the policy is refused, and the tests
assert that every registered route is mapped.

| Credential | How you get it | Scopes | Lifetime |
| --- | --- | --- | --- |
| Owner session | Dashboard sign-in, or `POST /api/v1/auth/login` with the owner password | All, including the owner-only ones | 12 h absolute, 30 min idle (`API_SESSION_HOURS`, `API_SESSION_IDLE_MINUTES`) |
| Service token | `python -m job_hunter.auth create-token --name … --scopes …` | Only `read`, `read_private`, `pipeline`, `form_assist`, `safety:stop` | 90 days by default (`--days`) |
| Ticket | `POST /api/v1/gmail/connect-ticket` (owner) | Opens the Gmail connect page once | 2 min, single use |

Owner-only scopes can never be given to a service token, and a tampered token row is filtered
too:

* `review` (edit/withdraw packets, profile, job outcomes, decision-queue answers and job
  decisions, resolving an application attempt);
* `approve`;
* `send` (send, reconcile, resolve);
* `identity` (confirm or revoke an employer);
* `safety:resume` (turning the emergency stop **off**);
* `admin` (Gmail connect).

Turning the stop **on** needs only `safety:stop`, so automation can stop everything but never
resume it.

Browser protections (`HostOriginGuard`):

* The `Host` header must be one of `API_ALLOWED_HOSTS` (default `localhost,127.0.0.1,::1,api`).
  This defeats DNS rebinding.
* An `Origin` header must be in `API_ALLOWED_ORIGINS`, which is empty by default.
* Cross-site requests (`Sec-Fetch-Site`) are refused. The only exception is a top-level
  navigation to the Gmail connect/callback hops.
* Credentials are accepted only in the `Authorization: Bearer` header. No cookie authenticates
  anything, so there is no CSRF surface.
* `/docs`, `/redoc` and `/openapi.json` are disabled.
* `/api/v1/health` returns only `{"status": "ok"}`. The configuration moved to the
  authenticated `/api/v1/system/status`.

Storage and logging:

* The owner password is stored only as a salted scrypt hash (`api_credentials`).
* Tokens are random, shown once, and stored only as SHA-256 (`api_tokens`).
* Audit events record token IDs and scopes, never secrets.
* Query strings are redacted from the uvicorn access log (OAuth codes, tickets). Request bodies,
  CVs and tokens are never logged.

### Bootstrap (once, on the host)

```bash
docker compose exec api python -m job_hunter.auth set-password            # prompts twice; ≥ 12 characters
docker compose exec api python -m job_hunter.auth create-token --name n8n --scopes read,pipeline
```

* **n8n:** create a credential of type *Header Auth* named exactly **Job Hunter API token**.
  Set Name to `Authorization` and Value to `Bearer <token>`. The workflow JSON refers to it by
  name only.
* **launchd recovery job** (optional): create a token with `--scopes pipeline`, save it to a
  file with `chmod 600`, then run
  `scripts/launch_agent.py install-scheduler --token-file <file>`. That command writes an
  owner-only curl header file under `~/Library/Application Support/YuvrajAIJobHunter`; the
  plist only names that file.
* **Form assistant:** create a token with `--scopes read_private,form_assist`, then pass
  `--token-file` (chmod 600) or set `JOB_HUNTER_API_TOKEN`.
* **Health check:** set `JOB_HUNTER_API_TOKEN` to a token with `read`.

### Recovery and invalidation

| Situation | Command (`python -m job_hunter.auth …`) |
| --- | --- |
| Forgot the password | `set-password` (on the host, which proves physical access). Every session and ticket is revoked. |
| A client address is locked out after `API_LOGIN_MAX_FAILURES` (5) failures (exponential back-off, max 1 h) | `unlock` (every address) or `unlock --source <address>` (the address is in the `auth_login_failed` audit events) |
| Log out everywhere | `revoke-sessions` |
| A token leaked | `list-tokens`, then `revoke-token <id>`; or `revoke-all` and re-issue |
| Rotate automation | `create-token` a new one, update n8n/launchd, `revoke-token` the old one |

### Login throttling

Failed logins are throttled **per client address**: the TCP peer, since the API runs with
`--no-proxy-headers`.

* Each address has its own failure count. After 5 failures it is locked for 60 s, then 120 s,
  and so on up to an hour.
* While an address is locked, even the correct password is refused from it. That limits
  password guessing from each address.
* Failures are forgotten after 24 hours without a new one. A successful login clears only its
  own address.
* At most 64 failing addresses are tracked. Further unknown addresses share one overflow
  bucket. Addresses that signed in successfully in the last 30 days always keep their own
  bucket.
* You sign in through the dashboard container, which has its own address on the compose
  network. A process that spams wrong passwords locks only its own address:
  * a host process reaching the published port arrives from the Docker gateway address;
  * a compromised n8n arrives from its own container address.
* Every failure is audited with its address.

Known limits:

* **Same-address processes.** Everything that reaches the API through the published port
  `127.0.0.1:8000` shares one address, the Docker gateway. Another process on the host can
  therefore lock out logins made directly from the host (CLI, scripts). It cannot lock out the
  dashboard. Clear the lock with `unlock --source <gateway address>`.
* **Overflow.** An attacker who controls more than 64 addresses can lock the shared overflow
  bucket. Only addresses that have never signed in fall into it. Only the host and the compose
  network can reach the API, so that many addresses is unlikely.
* **Guessing budget.** The total number of guesses grows with the number of addresses an
  attacker controls. Within these limits that stays small: about 30 guesses per address per
  day, each costing a scrypt hash, against a password of at least 12 characters.
* **Same macOS user.** A process running as your macOS user can read anything you can,
  including `.env`, stored tokens and the database. The API cannot defend against that; it is
  the host's trust boundary.

## Data handling

* CV, tailored CVs, evidence screenshots, tokens, database and workbook live in git-ignored `data/private/` or the private Docker volumes; files are created with mode 600, directories 700.
* The owner asked for visible copies of tailored CVs: `~/Documents/Job Hunter/Tailored CVs` (mode 700) is the only Mac folder mounted into the api container (at `/visible-cvs`, writable). Copies there are mode 600 and never overwrite a file. If macOS Desktop & Documents sync to iCloud is on, that folder syncs like the rest of `~/Documents`.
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
# consistent, verified online backup of the live database (mode 600, never overwrites)
docker compose exec api python -m job_hunter.db_backup
```

### Migrations, deployment and rollback

See [DEPLOYMENT.md](DEPLOYMENT.md). In summary:

* The API never migrates implicitly: `RUN_MIGRATIONS=1` is an explicit, one-off step that first
  takes a verified backup (`python -m job_hunter.db_backup`).
* The API refuses to start on a schema that is not the one its code needs.
* Downgrades archive identity, dispatch, credential and hand-off evidence instead of deleting it.
* The `20261207_07` downgrade **refuses** while the application-attempt ledger holds anything
  older code would stop enforcing: open or handed-off attempts, including completed ones, and
  active posting claims. Fix forward instead
  ([DEPLOYMENT.md](DEPLOYMENT.md#rolling-back-phase-b)).
* **A downgrade does not make older code safe.** `main` (5cc8236) and every commit before
  08fc5e6 have **no API authentication**. Never start their API on the real database. During
  a rollback the API stays stopped or isolated, and access reopens only with authenticated code
  (08fc5e6 with `EMAIL_SEND_ENABLED=false`, or later). See
  [DEPLOYMENT.md](DEPLOYMENT.md#rolling-back) for the procedure, stop conditions and the tested
  rehearsal.

Backups taken during Phase 2: `data/private/backups/job_hunter-pre-phase2-20261202-131050.sqlite3` and `job_hunter-pre-deploy-20261202-134627.sqlite3`. Migration `20261202_03` is reversible (`alembic downgrade 20261202_02`; the only loss is that relocation vs. country rejections collapse into one value). To restore any backup, follow [DEPLOYMENT.md](DEPLOYMENT.md#restoring-a-backup). Stop n8n, the dashboard and the API. Copy the file into the `jobagent_jobhunter_db` volume as `job_hunter.sqlite3`. Then upgrade it with the current, authenticated code. Never start the Phase 2 API to match a Phase 2 backup.
