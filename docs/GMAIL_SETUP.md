# Gmail setup (optional)

Gmail is used for **preview drafts**. Sending exists in code but is blocked unless you deliberately enable it (see section 4). Nothing is ever reported as sent unless the Gmail API returns the message with the `SENT` label.

## 1. Create an OAuth client (once)

1. Open Google Cloud Console → create (or pick) a project → **APIs & Services → Library** → enable **Gmail API**.
2. **Google Auth Platform → Branding/Audience**: set it up for your own account. If the app stays in *Testing*, add your Gmail address as a test user (Google expires refresh tokens for Testing apps after 7 days; you will then reconnect).
3. **Clients → Create client → Web application**. Authorised redirect URI, exactly:
   `http://localhost:8000/api/v1/gmail/callback`
4. Copy the client ID and secret into the ignored `.env`:
   ```
   GOOGLE_OAUTH_CLIENT_ID=...
   GOOGLE_OAUTH_CLIENT_SECRET=...
   ```
5. Optional reply detection: `GMAIL_REPLY_TRACKING_ENABLED=true` (adds the read-only scope `gmail.readonly`; without it the app only requests `gmail.compose`).
6. Restart: `LOCAL_UID=$(id -u) LOCAL_GID=$(id -g) docker compose up -d --build api dashboard`.

## 2. Connect

Sign in to the dashboard → **Applications & outreach** → **Connect Gmail** → **Open Google consent**. The link carries a single-use ticket valid for two minutes, because a browser navigation cannot carry the API's bearer token. Google shows the requested scopes; approve. The refresh token is saved to the private Docker volume at `PRIVATE_DATA_DIR/google/gmail-token.json` (directory 700, file 600). It is never logged or committed. To disconnect, revoke the app at <https://myaccount.google.com/permissions> and delete that file.

## 2a. Read-only inbox (recommended first; separate from the above)

The read-only inbox reads **Naukri job alerts** (title and company only; links are never opened),
**application confirmations** and **employer replies**. It has its own token with **only**
`gmail.readonly`, saved to `PRIVATE_DATA_DIR/google/gmail-readonly-token.json` (600). It cannot
send: a grant that also contains a compose, send, modify, insert, settings or full-mail scope is
refused and never saved, and the client only ever issues `GET` requests to the Gmail API.

Connect it with an admin session: `POST /api/v1/gmail/readonly/connect-ticket`, then open the
returned path in the browser (single-use, two minutes). It uses the same redirect URI as above.
`POST /api/v1/inbox/sync` (n8n, weekdays 09:00 IST) reads the last 14 days once per message;
`GET /api/v1/inbox/messages` and `GET /api/v1/inbox/naukri-leads` show the results. Confirmations
and replies are used by the verifier's duplicate check and the supervisor; nothing is changed in
your mailbox. To disconnect, revoke the app at <https://myaccount.google.com/permissions> and delete
that file.

## 3. Create a draft

Open an outreach packet → read the recipient, message, evidence and attachment → record the local review → **Create Gmail draft (unsent)**. The review is tied to the exact recipient, subject, body and resume bytes. Any change requires another review. The Gmail draft includes the job's **tailored CV PDF** when available (otherwise the original CV). The draft ID is stored on the packet. Creating a draft never sends anything.

The draft is a **preview** in your mailbox. It is never what gets sent: anyone or anything holding a Gmail grant can edit a draft after the app checked it, and Gmail offers no conditional (versioned) draft send. So checking a draft can never bind what `drafts.send` would send.

## 4. Sending (disabled by default)

Sending requires **all** of:

* `DRY_RUN=false` and `EMAIL_SEND_ENABLED=true` in `.env` (and `FOLLOW_UP_SEND_ENABLED=true` for follow-ups);
* emergency stop off and the daily cap not reached;
* an approval you recorded in the dashboard (**Approve this exact content**). Editing the packet or its resume afterwards invalidates it;
* the recipient published by the employer's independently verified, unexpired identity (see `docs/APPLICATION_WORKFLOW.md`);
* an owner session: `send` is an owner-only API scope that no service token can hold.

### What is sent: the approved bytes, never the draft

1. The app builds one RFC 5322 message from the approved packet (`job_hunter/outbound_email.py`).
   * It contains exactly one plain recipient, the subject, the body and the approved attachment
     bytes.
   * It has a fixed `Date`, a unique `Message-ID` (`<jh-<token>@job-hunter.invalid>`) and a
     deterministic MIME boundary.
   * The only headers are `To`, `Subject`, `Date`, `Message-ID` and the MIME headers. There is
     no Cc, Bcc or Reply-To.
2. The bytes are parsed again and checked against the approved recipient, subject, body and
   attachment hash.
3. Their SHA-256 is recorded in `email_dispatches.rfc822_sha256`.
4. These exact bytes are sent with Gmail's `messages.send` (the `gmail.compose` scope is enough).
   * The Gmail client refuses to send without the hand-off ticket that the state machine issues
     for exactly that digest.
   * `drafts.send` is no longer used anywhere.
5. The preview draft is checked after the reservation and before the message is rendered:
   * If it no longer matches the approved packet, the reservation is released, the send is
     refused (409), and nothing is sent.
   * After a successful send, the draft is deleted if it still matches, so sending it by hand
     cannot duplicate the email.
   * If it was edited, it is kept and flagged `kept_changed`; its content was **not** sent.

### Serialization with withdrawal and the emergency stop

The send runs through a durable state machine (`job_hunter/email_dispatch.py`, table `email_dispatches`):

1. **Reserve** (`APPROVED` → `SENDING`, dispatch `reserved`).
   * One write-locked transaction re-runs every check against the database.
   * A withdrawal, dismissal, revocation or edit that committed first wins, and nothing is
     reserved.
   * Only one active dispatch per email can exist (enforced by a partial unique index).
2. **Begin** (`reserved` → `dispatching`). The exact message is rendered and its digest recorded.
3. **Hand-off**, in three steps:
   1. **One write-locked transaction.** It runs the final check: withdrawal, emergency stop,
      approval of exactly this content, switches, gates, verified recipient and unchanged bytes.
      It writes a supplementary, fsync'd marker file. Then it commits a `handoff` row in the
      append-only `email_dispatch_events` table. SQLite runs with `synchronous=FULL`, so the
      commit is durable before Gmail is called.
   2. **The Gmail request**, outside any transaction.
   3. **Recording the outcome** in a second write-locked transaction.

**Point of no return:** the commit of the `handoff` row. The database is authoritative. The
marker file is supplementary evidence, and its absence never proves that nothing was sent.

* A withdrawal or emergency stop that commits *before* that point (after reserve or after
  begin) cancels the dispatch. The hand-off's locked check then refuses, Gmail is never called,
  and the response says `prevented: true`.
* One that comes *after* it does not wait for the request. It is told the truth:
  `prevented: false`, listed under `not_prevented`, and the message "may have been sent".
* No withdrawal is ever reported as having prevented an email that was handed to Gmail.

### Outcomes and recovery

* **`SENT`:** only when Gmail returns the message with the `SENT` label.
* **Definite refusal** (401, 403, 429, no connection): nothing was sent. The approval is revoked
  and the packet returns to `AWAITING_APPROVAL`, or to `DISMISSED` if it was withdrawn
  meanwhile. Approve it again before any retry.
* **Anything else:** `SEND_UNCERTAIN`. It is **never retried automatically**.
* **Crash recovery** (`POST /api/v1/email-dispatches/recover`, also run before every send) acts
  only after a dispatch's lease expires:
  * A `reserved` row with no hand-off row and no marker never began. It is expired as not sent,
    and the packet returns to `APPROVED`.
  * **Every other interrupted dispatch becomes `SEND_UNCERTAIN`.** This includes any
    `dispatching` row, with or without a hand-off row, and any marker that is present, deleted,
    corrupt, truncated or inconsistent with the database. The evidence found is recorded in a
    `recovery` row.
  * `SEND_UNCERTAIN` keeps the packet's only active dispatch slot (partial unique index).
    Approval, review, withdrawal, job closing, the orchestrator and status transitions cannot
    move it back to `APPROVED`.
* **Late answers.** Gmail may answer after recovery marked the dispatch uncertain (a hung
  request). An acceptance is recorded as `SENT`; a definite refusal as not sent, which needs a
  fresh approval. An unknown answer changes nothing.
* **Markers the database does not know**, for example after restoring a backup: sends to that
  packet are refused (409, "not in the database"), and so are all sends when the marker cannot
  be read. See [DEPLOYMENT.md](DEPLOYMENT.md#after-restoring-a-backup).
* **`POST /api/v1/applications/{id}/reconcile-send`** searches your Sent mail for the unique
  `Message-ID`. A match with the `SENT` label proves it was sent.
  * This needs the optional read-only scope (`GMAIL_REPLY_TRACKING_ENABLED=true`, then reconnect).
  * Absence never proves "not sent". The packet stays `SEND_UNCERTAIN`.
* **`POST /api/v1/applications/{id}/resolve-send`** with `{"outcome": "sent" | "not_sent"}`
  records your own check of the Sent folder. Only the owner can call it: the `send` scope is
  owner-only. `not_sent` revokes the approval, so re-approve before any retry.

**Unavoidable uncertainty.** A request that reached Gmail cannot be recalled. A crash between
Gmail accepting a message and the outcome commit looks the same as a crash just before Gmail
received it. Both are recorded as `SEND_UNCERTAIN`, never guessed.

Every step is an audit event: approval, reservation, begin with the message digest, hand-off,
outcome, recovery, resolution, cancellation, withdrawal and draft cleanup. The hand-off,
outcome, recovery and resolution are also rows in `email_dispatch_events`, which cannot be
updated or deleted.

With reply tracking on, replies are detected per thread from senders other than you. A reply
marks the packet `REPLY_RECEIVED` and cancels pending follow-ups.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `redirect_uri_mismatch` | The redirect URI in Google must match `GOOGLE_OAUTH_REDIRECT_URI` exactly |
| "did not return an offline refresh token" | Remove the app from your Google account permissions and connect again |
| Reconnect needed every 7 days | The OAuth app is in Testing; publish it for your own use or reconnect |
| Reply check or reconcile says read-only scope missing | Set `GMAIL_REPLY_TRACKING_ENABLED=true`, restart, reconnect (or resolve the send yourself) |
| Send refused: "draft changed after review" | The preview draft was edited in Gmail. Update the packet locally, review and approve again |
| "Connect link is missing, used or expired" | Click **Connect Gmail** again; each link works once, for two minutes |
