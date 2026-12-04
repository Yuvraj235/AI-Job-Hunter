# Gmail setup (optional)

Gmail is used for **drafts**. Sending exists in code but is blocked unless you deliberately enable it (see the last section). Nothing is ever reported as sent unless the Gmail API returns the message with the `SENT` label.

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

Dashboard → **Applications & outreach** → **Connect Gmail**. Google shows the requested scopes; approve. The refresh token is saved to the private Docker volume at `PRIVATE_DATA_DIR/google/gmail-token.json` (directory 700, file 600). It is never logged or committed. To disconnect, revoke the app at <https://myaccount.google.com/permissions> and delete that file.

## 3. Create a draft

Open an outreach packet → read the recipient, message, evidence and attachment → record the local review → **Create Gmail draft (unsent)**. The review is tied to the exact recipient, subject, body and resume bytes. Any change requires another review. The Gmail draft includes the job's **tailored CV PDF** when available (otherwise the original CV). The draft ID is stored on the packet. Creating a draft never sends anything.

## 4. Sending (disabled by default)

Sending a draft requires **all** of:

* `DRY_RUN=false` and `EMAIL_SEND_ENABLED=true` in `.env` (and `FOLLOW_UP_SEND_ENABLED=true` for follow-ups),
* emergency stop off and the daily cap not reached,
* an approval you recorded in the dashboard (**Approve this exact content**) — editing the packet or its resume afterwards invalidates it,
* the recipient published by the employer's independently verified identity (see `docs/APPLICATION_WORKFLOW.md`).

Sending is serialized with withdrawal through a durable state machine (`job_hunter/email_dispatch.py`, table `email_dispatches`):

1. **Reserve** (`APPROVED` → `SENDING`): one write-locked transaction re-reads the packet and runs every check above against the database. A withdrawal, dismissal, revocation or edit that committed first wins: nothing is reserved and nothing is sent. Only one active dispatch per email can exist (a partial unique index enforces it).
2. **Verify the draft**: the app reads the Gmail draft and checks its recipient, subject, body and attachment against the approved packet. A changed Gmail draft releases the reservation.
3. **Begin** (`reserved` → `dispatching`): the Gmail client itself performs this second locked compare-and-set immediately before calling `drafts.send`, re-checking approval, content, draft, switches, emergency stop, gates and recipient identity. A withdrawal that landed after the reservation cancels it here, so Gmail is never called. The client refuses anything but a live reservation (a permission decision or a reused, forged or expired reservation is refused).
4. **Outcome**: `SENT` only when Gmail confirms the SENT label. A definite refusal (401, 403, 429, no connection) returns the packet to `APPROVED` (or `DISMISSED` if it was withdrawn meanwhile); anything else is `SEND_UNCERTAIN` and is **never retried automatically**.

Withdrawing (`POST /api/v1/applications/{id}/withdraw`, dismissing, revoking the approval, closing the job or a failed gate) answers truthfully: `prevented: true` only if nothing was or can be handed to Gmail; once dispatch began it says the email may already be with Gmail and cannot be recalled, revokes the approvals and records the request.

Recovery and uncertainty:

* `POST /api/v1/email-dispatches/recover` (also run before every send): a reservation whose 5-minute lease expired before dispatch began is released as not sent; a dispatch interrupted after it began (10-minute lease) becomes `SEND_UNCERTAIN`.
* `POST /api/v1/applications/{id}/reconcile-send` checks Gmail read-only: a draft that still exists was not sent; a message with the SENT label was. Otherwise it stays uncertain.
* `POST /api/v1/applications/{id}/resolve-send` with `{"outcome": "sent" | "not_sent"}` records your own check of the Sent folder; `not_sent` revokes the approval, so re-approve before any retry.

Every step (approval, reservation, start of dispatch, outcome, failure, cancellation, withdrawal) is an audit event. Replies (with reply tracking on) are detected per thread from senders other than you, mark the packet `REPLY_RECEIVED` and cancel pending follow-ups.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `redirect_uri_mismatch` | The redirect URI in Google must match `GOOGLE_OAUTH_REDIRECT_URI` exactly |
| "did not return an offline refresh token" | Remove the app from your Google account permissions and connect again |
| Reconnect needed every 7 days | The OAuth app is in Testing; publish it for your own use or reconnect |
| Reply check says read-only scope missing | Set `GMAIL_REPLY_TRACKING_ENABLED=true`, restart, reconnect |
