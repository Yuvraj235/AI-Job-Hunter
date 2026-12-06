# Employer form assistance (Playwright)

The form assistant opens one official employer page in a local Chromium window, finds the
application or careers-contact form, fills it with verified information only, saves
evidence, and then stops. It is a *pre-filling* tool: **it never clicks Submit and never records
a submission.** Phase B replaced the old `--submit` path with two modes:

* **Preview** (default): fills a copy of the form with verified values, blocks every non-GET
  request and navigation, disables the submit buttons and uploads nothing. Nothing can leave
  the browser.
* **Assist** (`--assist`): for an approved packet only. It reserves an attempt in the
  submission ledger, fills the form, uploads the approved CV after the hand-off is recorded,
  and gives the window to you. **You** review and click Submit, then tell the dashboard
  whether you submitted.

Code: `job_hunter/browser/form_assistant.py` · CLI: `scripts/form_assist.py` ·
Form classification: `job_hunter/forms.py` · Tests: `tests/test_form_assistant.py`.

## Workflow

1. **URL safety.** LinkedIn and Indeed URLs are refused before a browser starts. Only
   `http(s)` URLs on public internet hosts (standard ports, no embedded credentials) are
   accepted; private and local addresses are refused. The same check runs again on the
   final URL after any redirect.
2. **One page only.** The assistant loads the given page and does not crawl.
3. **Form selection and classification.** Every form on the page is classified with
   `job_hunter.forms.classify_form` as `recruitment`, `general_contact`, `sales`,
   `support`, `newsletter` or `unknown`. A recruitment form is preferred. A form is used
   only when it is *appropriate for recruitment*: a careers/application form, or a general
   contact form on a page that explicitly invites job or CV enquiries. Sales, support,
   newsletter and unclear forms are never used; the run returns `blocked`.
4. **Fill plan.** `plan_fill()` maps fields deterministically to:
   - the imported candidate profile: full name (split into first/last name when the form
     asks), email, phone, location (city/country), and the LinkedIn/GitHub/website links
     **only when they are present in the profile**;
   - the prepared application packet: its saved candidate snapshot, cover letter, tailored
     CV file, and prepared answers to specific questions. The snapshot is included in the
     approval hash, so a profile reimport cannot silently change form values. Text fields
     are pre-filled locally; a CV file is not selected or uploaded until the submission
     guard passes.
   A required field with no verified value is listed in `unresolved_required`; nothing is
   guessed. Password and OTP/verification-code fields are never filled. Consent, terms and
   privacy checkboxes are never ticked — the human does that.
5. **Evidence.** A full-page screenshot and a JSON sidecar (inspection + fill plan, with
   email/phone values redacted and only the CV file name) are written to
   `PRIVATE_DATA_DIR/evidence/forms/` (directory mode `700`, files mode `600`).
6. **Stop conditions.** A CAPTCHA (reCAPTCHA, hCaptcha, Turnstile, Arkose and similar
   markers in the page or its frames), a login wall, or any unresolved required field
   returns `manual_action_required` with `manual_completion_url` — the human finishes in
   the open window. The assistant never tries to solve or bypass CAPTCHA, OTP, MFA or
   anti-bot checks and uses no stealth tooling.
7. **ATS questions (Greenhouse first).** When the packet has an `_ats_form` (the employer's
   questions fetched from the provider's public API and mapped to verified facts or your
   approved answers), each field is matched on its name, `job_application[...]` name, id or a
   unique label. Answered fields are filled with the approved value; a question that is
   missing, ambiguous or unsupported stops the run before anything is reserved. Consent and
   demographic questions are never answered by the assistant: they are listed as *owner
   fields* for you to complete on the form.
8. **Assist mode: the submission ledger.** `--assist` runs, in order:
   1. `POST /applications/{id}/attempts`: reserve. The API re-checks the exact approval and
      content hash, `ASSISTED_SUBMIT_ENABLED`, `DRY_RUN`, the emergency stop and daily cap, the
      canonical posting (no other packet or earlier attempt for it) and a vacancy check made
      seconds earlier. An unresolved or *uncertain* earlier attempt blocks a new one.
   2. Fill. Any stop condition (CAPTCHA, login, unknown question, emergency stop) releases
      the reservation; nothing was handed off.
   3. `POST .../attempts/handoff`: the API re-checks everything and durably records the
      hand-off **before** the CV is uploaded. If it refuses, nothing is uploaded.
   4. Upload the approved CV (bytes must match the packet's tailored attachment), show a
      banner, and wait for you (45 minutes by default).
   5. After you act, the page is inspected for a confirmation (a URL containing `thank`,
      `success`, `submitted` or `confirmation`, or text such as "application received") and
      `POST .../attempts/outcome` stores it as `awaiting_owner_confirmation` or `uncertain`.
   6. You resolve the attempt in the dashboard (**Decision queue → Attempts**): *I submitted
      it* marks the packet SUBMITTED with an auditable record; *I did not submit it* revokes
      the approval and returns the packet to review.
   A crash after the hand-off leaves the attempt `uncertain` once its lease expires; an
   uncertain attempt is never retried automatically and must be resolved first.

Result statuses: `prefilled_awaiting_approval` (preview finished), `manual_action_required`,
`blocked`, `owner_confirmation_detected` and `owner_outcome_unknown` (assist: what the page
showed after you acted; never a submission record by itself), `failed`. The API refuses a
form result claiming `submitted_confirmed` or `submitted`.

## Running it

Playwright runs on the Mac host (not inside Docker) so you can watch the browser:

```bash
.venv/bin/python -m pip install -e '.[browser]'
```

```bash
.venv/bin/python -m playwright install chromium
```

Preview a prepared application packet (headed window; requests and navigation are blocked):

```bash
.venv/bin/python scripts/form_assist.py --application-id 12
```

Owner-assisted attempt for an **approved** packet (needs `ASSISTED_SUBMIT_ENABLED=true` and
`DRY_RUN=false`, both off by default; the assistant still never clicks Submit):

```bash
.venv/bin/python scripts/form_assist.py --application-id 12 --assist --cv data/private/tailored_cvs/<file>.pdf
```

List a page's fields without filling anything:

```bash
.venv/bin/python scripts/form_assist.py --url https://careers.example.com/apply --inspect-only
```

Options: `--cv PATH` selects a specific CV (it must be under `data/private/`; for an
application packet, its bytes must match the exact approved tailored attachment); `--kind
contact_form` for a careers-contact form (preview only); `--headless` (preview only);
`--assist` (approved application packets only, visible browser only).

The CLI reads the packet from `GET /api/v1/applications/{id}` and the profile from
`GET /api/v1/profile`, and posts its result to `POST /api/v1/applications/{id}/form-result`
(if that endpoint is unavailable it prints a warning and only prints the result). In assist
mode it also calls the attempt routes above with a service token holding the `form_assist`
scope; resolving an attempt needs the owner session (dashboard). If the API is unreachable or
the emergency stop is on, the assistant refuses to fill the page.

## Limitations

- Tailored CVs are generated inside the Docker private volume. If the host cannot see the
  approved attachment, the CLI stops; it never substitutes the original resume. Place an
  exact copy of the approved tailored attachment under `data/private/` or let the human
  finish the form manually.
- Host-side approvals: the CLI asks the local API for every decision (prefill guard,
  reserve, hand-off), so approvals recorded in the dashboard apply. Any API error is treated
  as a denial. While `DRY_RUN=true` or `ASSISTED_SUBMIT_ENABLED=false` the API refuses to
  reserve an attempt, so only preview runs.
- Preview blocks requests the page itself makes after load; it cannot stop a page that
  submits data during the initial load, which an employer application page does not do.
- Field matching is label/name based. Unusual widgets (custom dropdowns, multi-step
  wizards, iframes from embedded ATS widgets, rich-text editors) may be left unfilled and
  will show as unresolved or need manual completion.
- Multi-page applications are filled on the first page only; you complete the rest.
- Confirmation detection is heuristic and only informs your resolution: the packet is
  marked SUBMITTED only when you say so in the dashboard.
- Only Greenhouse has an ATS question adapter. Other providers fall back to label matching
  and stop on unanswered required fields.
- Tests use local fixture pages only; the assistant has not been run against a real
  employer form in this phase.
