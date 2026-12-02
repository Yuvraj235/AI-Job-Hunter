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
* an approval you recorded in the dashboard (**Approve this exact content**) — editing the packet or its resume afterwards invalidates it.

Before sending, the app reads the Gmail draft and checks its recipient, subject, body and attachment against the approved packet. A changed Gmail draft is refused. Then **Send via Gmail** calls `drafts.send`; the packet becomes `SENT` only when Gmail confirms it. Replies (with reply tracking on) are detected per thread from senders other than you, mark the packet `REPLY_RECEIVED` and cancel pending follow-ups.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `redirect_uri_mismatch` | The redirect URI in Google must match `GOOGLE_OAUTH_REDIRECT_URI` exactly |
| "did not return an offline refresh token" | Remove the app from your Google account permissions and connect again |
| Reconnect needed every 7 days | The OAuth app is in Testing; publish it for your own use or reconnect |
| Reply check says read-only scope missing | Set `GMAIL_REPLY_TRACKING_ENABLED=true`, restart, reconnect |
