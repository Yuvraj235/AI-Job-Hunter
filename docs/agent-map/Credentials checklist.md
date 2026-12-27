---
tags: [hub, status/needs-setup]
---
# Credentials checklist

Put keys only in the project's `.env` file, which git ignores. Never paste them into a chat.

## Now (no deployment needed)
1. **Google OAuth client for Gmail.** See [[Gmail]].
   - Enable the Gmail API: https://console.cloud.google.com/apis/library/gmail.googleapis.com
   - Audience: keep it in *Testing* and add your own address as a test user: https://console.cloud.google.com/auth/audience
   - Create the client (*Web application*): https://console.cloud.google.com/auth/clients
     - Redirect URI: `http://localhost:8000/api/v1/gmail/callback`
   - In `.env`: `GOOGLE_OAUTH_CLIENT_ID=…` and `GOOGLE_OAUTH_CLIENT_SECRET=…`
   - **Do not press "Connect Gmail" yet.** The read-only connection ([[Inbox Reader]]) is still being built, and today's button also asks for permission to compose and send.
2. **Adzuna API keys.** See [[Adzuna]].
   - Sign up: https://developer.adzuna.com/signup
   - In `.env`: `ADZUNA_APP_ID=…` and `ADZUNA_APP_KEY=…`
3. **Naukri job alerts.** See [[Naukri job alerts]].
   - On https://www.naukri.com create job alerts for remote AI/ML roles, delivered to the Gmail account you will connect.
4. **n8n owner login.** See [[n8n]].
   - http://localhost:5678: your n8n account (made the first time you opened it).

## At the next deployment (see [[Deployment status]])
5. **Dashboard owner password:** `docker compose exec api python -m job_hunter.auth set-password`
6. **n8n API token.** This is how [[n8n]] signs in to the [[Python API]].
   - `docker compose exec api python -m job_hunter.auth create-token --name n8n --scopes read,pipeline`
   - In n8n: *Credentials → New → Header Auth*, named exactly **Job Hunter API token**
     - Name: `Authorization`
     - Value: `Bearer <token>`
   - Re-import `n8n/workflows/daily-discovery.json`.
7. **Form-assistant token:** `create-token --scopes read_private,form_assist`, saved to a file with `chmod 600`.

## Later, only after its security review
8. **Gmail sending** (`gmail.send`), as a separate token. See [[Role 5 - HR emailer]].

## Optional
- **Indeed:** already connected inside Claude as a connector (search only). See [[Indeed connector]].
- **Local AI model:** Ollama (`LLM_PROVIDER=ollama`, `OLLAMA_MODEL=qwen3:8b`). No key needed.
