# Employer form assistance (Playwright)

The form assistant opens one official employer page in a local Chromium window, finds the
application or careers-contact form, fills it with verified information only, saves
evidence, and then stops. It is a *pre-filling* tool. Submission exists but is blocked by
default and only runs when every permission gate passes.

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
7. **Submission (off by default).** With `submit=True` the assistant calls
   `PermissionGuard.require()` for `application_submit` (or `contact_form_submit`) before
   filling personal data, then checks again immediately before the click. That
   requires: emergency stop off, `DRY_RUN=false`, `AUTO_SUBMIT_ENABLED=true` (or
   `CONTACT_FORM_SUBMIT_ENABLED=true`), a current human approval for this exact packet
   content (approvals are invalidated when content changes), and the daily cap not reached.
   If any gate fails the run returns `blocked` and the submit button is **not** clicked.
8. **Confirmation.** After a permitted click, the result is `submitted_confirmed` only when
   the employer page shows evidence: a new URL containing `thank`, `success`,
   `submitted` or `confirmation`, or page text such as "thank you" or "application
   received". Otherwise it is `submit_unconfirmed` and must be checked manually; it is never
   reported as a success.

Result statuses: `prefilled_awaiting_approval`, `manual_action_required`, `blocked`,
`submitted_confirmed`, `submit_unconfirmed`, `failed`.

## Running it

Playwright runs on the Mac host (not inside Docker) so you can watch the browser:

```bash
.venv/bin/python -m pip install -e '.[browser]'
```

```bash
.venv/bin/python -m playwright install chromium
```

Pre-fill a prepared application packet (headed window, no submission):

```bash
.venv/bin/python scripts/form_assist.py --application-id 12
```

List a page's fields without filling anything:

```bash
.venv/bin/python scripts/form_assist.py --url https://careers.example.com/apply --inspect-only
```

Options: `--cv PATH` selects a specific CV (it must be under `data/private/`; for an
application packet, its bytes must match the exact approved tailored attachment); `--kind
contact_form` for a careers-contact form; `--headless`; `--submit` (still subject to every
gate above).

The CLI reads the packet from `GET /api/v1/applications/{id}` and the profile from
`GET /api/v1/profile`, and posts its result to `POST /api/v1/applications/{id}/form-result`
(if that endpoint is unavailable it prints a warning and only prints the result). The API
guard is used for prefill and submission; if the API is unreachable or the emergency stop
is on, the assistant refuses to fill the page.

## Limitations

- Tailored CVs are generated inside the Docker private volume. If the host cannot see the
  approved attachment, the CLI stops; it never substitutes the original resume. Place an
  exact copy of the approved tailored attachment under `data/private/` or let the human
  finish the form manually.
- Host-side approvals: with `--submit`, the CLI asks the local API
  (`POST /api/v1/permissions/check`) for every decision, so approvals recorded in the
  dashboard apply. Any API error is treated as a denial. While `DRY_RUN=true` or
  `AUTO_SUBMIT_ENABLED=false` the API always refuses, so no click happens.
- Field matching is label/name based. Unusual widgets (custom dropdowns, multi-step
  wizards, iframes from embedded ATS widgets, rich-text editors) may be left unfilled and
  will show as unresolved or need manual completion.
- Only the first identified submit control is used; multi-page applications stop after
  the first page for manual completion.
- Confirmation detection is heuristic. `submit_unconfirmed` always needs a manual check.
- Tests use local fixture pages only; the assistant has not been run against a real
  employer form in this phase.
