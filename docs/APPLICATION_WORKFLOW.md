# Employer application workflow

## What happens automatically (local only)

For each discovered AI/ML role the pipeline researches the employer, verifies India eligibility, scores the fit and, **only if every gate passes**, prepares a packet:

1. **Official channel.** If the listing came from an aggregator, the system looks for the same vacancy on the employer's own public ATS board (Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Personio). Boards already linked to the company (from its website or an earlier match) are checked first, then boards named after the company (e.g. `johnsnow`, `johnsnowlabs`). A posting is accepted only on the same title; a title that differs only by arrangement words or pay ("- Fully Remote | $85/hr") is accepted only when exactly one posting on the board fits; places are never ignored. Where the board reports an employer name (SmartRecruiters, Workable, Personio) it must match the company. Misses are rechecked after 3 days (`OFFICIAL_LOOKUP_RETRY_DAYS`); unreachable boards are retried on the next scan; at most `OFFICIAL_LOOKUP_BUDGET` lookups run per scan. The employer's own location and text then replace the aggregator's and eligibility is re-judged. (Live result on 2 Dec 2026: of 5 aggregator listings matched this way, only 1 was really open to India.)
2. **Tailored CV** (`tailored_cvs/job_<id>/…pdf|docx|md` in the private volume): skills, bullets and projects reordered for the role; nothing added or removed; a truth check proves every line comes from your CV. The original CV is never changed.
3. **Cover letter** quoting one verified sentence from the employer's own posting or site (with its URL) plus one or two verbatim CV highlights. Your role title, location and degree come only from the CV or from facts you confirmed yourself (a city that is in neither is written as "India", your stated base).
4. **Answers**: name, email, phone, location, links, "willing to relocate: No", "remote from India". Each value carries its provenance: `cv` (read from the CV text) or `candidate_confirmed` (you confirmed it, see below). Nothing else is used: no default city, no configured GitHub/portfolio link, and the LinkedIn/GitHub reference notes are stored as `unverified` and never enter candidate materials. Visa, salary, notice period, start date and years of experience are left blank unless you saved an answer for them in the dashboard (**Decision queue → Missing answers → remember**); a saved answer carries the provenance `candidate_confirmed`.
5. **Truth check.** The cover letter, every pre-filled answer, the tailored CV (header, summary, roles, skills, education, publications, achievements) and every recruiter email are checked line by line. A line must be a fixed template line, a verbatim CV highlight or a verified company quote; anything else is flagged, in the first person ("I led…") or the third person ("Test Candidate has…", "He holds…"). Any unsupported claim blocks the packet (`blocked_truth_check`); nothing is stored.
6. **Employer questions (Greenhouse).** For a Greenhouse posting the employer's own application questions are fetched from the public job-board API and each is mapped to a verified fact, a saved answer or your answer for this packet, with its provenance. Fields differ per posting, so nothing is assumed. A question that is required and unanswered, ambiguous (an option that does not match exactly) or unsupported is listed in `answers["_ats_form"].blocking`; consent and demographic questions are left for you to answer on the form. The question set is part of the approved content hash.
7. **One packet per posting.** The application URL is reduced to a canonical posting key (`ats:greenhouse:<board>:<id>`, or the host, path and identifying query parameters). If another packet already holds that posting, the job is marked `duplicate` with the holder recorded in `metadata.duplicate_posting`, and no second packet is prepared.
8. Status `AWAITING_APPROVAL`. Nothing has been sent.

## Gates before any packet (P0 hardening, Dec 2026)

A packet is prepared only when **all** of these pass. The match score is never consulted by them, so a score of 100 cannot override a failure. A failed check marks the job `rejected`; an unknown or ambiguous one marks it `needs_review` (the reasons are on the job and in `metadata.application_gates`).

| Check | Pass | Review | Reject |
|---|---|---|---|
| Remote | Listed as remote | Arrangement unstated, or "remote" contradicted by office wording | Hybrid or on-site |
| India | Explicit evidence with quote, URL, page type, timestamp, confidence ≥ 0.8 | Unknown, conflicting or low confidence, or an exclusion found only on a page not verified as the employer's | Excluded (e.g. "worldwide except India", "not hiring in India", US-only, another country's work authorisation) |
| Engagement | The posting states the relationship: direct employee ("as a full-time employee", "employed directly by", "direct hire", payroll), independent contractor, or employer of record | Not stated. A job type such as Full-time, Permanent or Contract describes hours or tenure, never the employer relationship, so it is not evidence | — |
| Seniority | Junior / entry-level / graduate / associate | Intern, or no level signal at all | Mid, senior, lead, staff, principal, director, levelled titles ("Engineer II", "L5") and mixed titles ("Junior/Senior") |
| Experience | At most 1 year required ("0-1", "up to 1", "1+") | Ambiguous ("several years") or none stated for an unlevelled title | More than 1 year ("1-2", "2+", "minimum 2"); the strictest mention wins |
| English | Labelled English or clear English text | Not enough text to tell | Another language required |
| Vacancy | Employer-origin posting (own domain, or an ATS board verified as the employer's), explicitly OPEN, verified within 72 h (`VACANCY_VERIFICATION_MAX_AGE_HOURS`), application link on the same board and posting | Unknown, unreachable, stale, future-dated, missing or malformed verification time, an aggregator link, an ATS board not verified as the employer's, or an application link on another board or posting | Closed |

Negative India wording beats generic worldwide wording unless the employer's own current posting for this role names India. That override is accepted only when the page is employer-controlled (the employer's domain or its verified ATS board), is this role's own posting (same URL or same title), carries an exact quote that itself names India, and was retrieved within 30 days and not in the future. Overrides that fail are kept in `eligibility_details.rejected_positive_overrides` with the reasons. An unrelated site can never override an exclusion. A company having employees or an office in India never counts. Careers evidence is trusted only from pages whose own URL or title is a careers or job page; a homepage, About or Products page is never relabelled as careers.

**Verification times** must be a full ISO date and time; a missing, malformed, date-only or future time never passes, and the comparison uses the system's UTC clock.

An aggregator application link never stands in for the employer's posting: the company-first lookup runs even when a job board supplies a link. If the employer page is not on a supported ATS, open it yourself, check it is open, and record it with **Employer's application URL** and `confirmed_open: true`; that counts as an explicit OPEN check for 72 hours. `confirmed_open` is a statement about the vacancy only. To also state that the page or board is the employer's, add `confirmed_employer_identity: true` (see below).

## Employer identity (second Codex review, Dec 2026)

Everything a job source says about the employer is a **claim**: its company URL, the company name, an ATS link, and every page fetched from them (company research only ever reads the URL the source supplied). Claims are kept as leads and shown in the evidence (`claimed_employer_domains`, `claims.slug_matches_company`, `claims.board_reports_company_name`), but they never make a page "the employer's own".

The employer's identity (its own domains and ATS boards) is established only by:

| Basis | How |
|---|---|
| `user_confirmed` | You confirm a domain or board: `POST /api/v1/employers/identity/confirm` with `{"company", "url", "confirmed": true}`, or `confirmed_employer_identity: true` on **Employer's application URL**. |
| `trusted_configuration` | An entry in your own board registry (`SOURCE_BOARDS_JSON` or `data/private/source_boards.json`) marked `"identity_verified": true`; its `company_url` is verified with it. Unmarked entries and boards discovered at runtime are sources only. |
| `linked_from_verified_domain` | An ATS board linked from a page on a domain that is already verified by one of the two bases above. |

Verified links are stored per company in `employer_identity_links` with the basis, evidence URL, who verified it and when; every change is an audit event. `GET /api/v1/employers/identity?company=…` shows them. `POST /api/v1/employers/identity/revoke` (`{"company", "kind": "domain"|"ats_board", "value", "reason"}`) revokes a link and every board derived from a revoked domain; a link you revoked can be re-verified only by your explicit confirmation. Confirming and revoking need the owner-only `identity` scope (an owner session).

**Which company and which domain (third Codex review).**

* The company key keeps word boundaries and punctuation: `"A B"`, `"AB"` and `"A.B"` are three
  employers. Only case, Unicode width/compatibility forms and runs of whitespace are treated as
  equal. Confirm each spelling you use.
* A domain is reduced to its registrable domain with the maintained Public Suffix List,
  **including its private section**: `tenant.appspot.com` is the tenant, never `appspot.com`.
* These are refused as an employer's domain:
  * IP literals (every IPv4 spelling, IPv6);
  * `localhost`;
  * private, special-use and reserved names (`.local`, `.internal`, `.corp`, `.home.arpa`,
    `.test`, `.onion` …);
  * single-label names and unknown suffixes;
  * public suffixes themselves;
  * hosting-platform tenants, ATS, aggregator, social and webmail domains.
* The same rule applies to confirmation, the registry, evidence and contacts, ATS relationships
  and vacancy verification. Subdomains of a verified domain (for example `careers.acme.ai`,
  `hr@mail.acme.ai`) still count.

**Trust expires and never outlives its basis.**

| Basis | Valid for | Renewed by | After revocation or expiry, re-verified by |
|---|---|---|---|
| `user_confirmed` | 365 days (`IDENTITY_CONFIRMATION_TTL_DAYS`) | confirming again | you only |
| `trusted_configuration` | 365 days (`IDENTITY_REGISTRY_TTL_DAYS`) | every scan while the registry entry stays marked | the registry, unless you revoked it |
| `linked_from_verified_domain` | 90 days (`IDENTITY_LINKED_BOARD_TTL_DAYS`) | being found again on the verified domain | being linked again from a verified domain |

* Reads apply these rules at once, before any sweep records them. An expired link is ignored.
  So is a registry link whose entry was removed or is no longer marked
  `"identity_verified": true` (or whose company changed), and so is a board whose parent domain
  is no longer valid. Each one is listed under `stale` with the reason.
* Every scan synchronizes the registry and sweeps expired links.
* Automation never overrides you:
  * A registry entry never replaces or renews your own confirmation.
  * A registry entry never revives a link you revoked.
* `{"replace": true}` on confirm makes the new domain the only one. Every other verified domain
  of that company, and every board derived from them, is revoked.

Losing trust in any way propagates to everything that relied on it:

* registry removal, flag change, expiry, revocation or replacement;
* derived boards are revoked (`cascade`);
* the company's stored application gates that had passed become `review` and are flagged
  `identity_revalidation_required`;
* every packet not yet handed to Gmail is withdrawn and its approvals revoked;
* an email already handed to Gmail is recorded, never reported as prevented.

Without a verified identity nothing is promoted: the vacancy check stays `review` ("The employer's identity is not independently verified…"), an India exclusion cannot be overridden, evidence from a claimed domain is not employer-owned, the job is not marked `COMPANY_VERIFIED`, no outreach is drafted and no email is sent. Legitimate ATS boards with unrelated slugs work once the relationship is established (you confirm the board, mark it in your registry, or the verified employer site links to it).

After this change every existing employer starts **unverified**. Confirm the employers you care about (or mark your registry entries) and run **Re-check** on their jobs.

Packets are capped at `APPLICATIONS_PER_DAY` (20; max 100). If a later check fails (posting closed, eligibility changed), the packet and its emails are withdrawn automatically with the reason, and **every earlier approval is revoked**: a `revoked` approval row is appended for each outbound action, so the permission guard and the API refuse to send or submit, and the old approval can never become usable again. Only a fresh approval given after the revocation counts, and approving a withdrawn or dismissed packet is refused. Dismissing a packet yourself revokes its approvals the same way. Packets you dismiss are never revived.

## Confirming facts that are not in your CV

A city, LinkedIn, GitHub, website or portfolio link that your CV does not state is left out of every CV, letter, email and form until you confirm it yourself:

```bash
# needs an owner session (the `review` scope): sign in with POST /api/v1/auth/login and use its token
curl -s -X POST http://localhost:8000/api/v1/profile/confirmed-facts \
  -H "Authorization: Bearer $OWNER_SESSION_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"location": "<your city>, India", "links": {"github": "https://github.com/<you>"}}'
```

Links must be https (`linkedin`, `github`, `website`, `portfolio`). An empty value withdraws a confirmation. The values are stored locally with `confirmed_by: local_user` and a timestamp, an audit event is written, and nothing is transmitted. Re-importing the CV keeps your confirmations.

## What you do (dashboard, no curl)

Everything below happens in the dashboard (`http://127.0.0.1:8501`, signed in as the owner). Each button calls the authenticated API with your owner session; service tokens (n8n, the form assistant) cannot use these owner-only routes.

**Decision queue** tab, top to bottom:

1. **Employer identity.** Strong matches blocked only because the employer is unverified, grouped by company, with the claimed domains, candidate URLs and evidence. Paste the employer's own careers or ATS URL, tick the confirmation box and **Confirm employer**; the affected jobs are re-checked and, if every gate now passes, a packet is prepared. **Revoke** (under *Verified employers*) undoes a confirmation: that employer's unsent packets are withdrawn (`DISMISSED`, approvals revoked) and its jobs return to review.
2. **Eligibility review.** Jobs with `UNKNOWN_REQUIRES_REVIEW` or low-confidence India evidence, with the quote, URL and reasons. You can **Re-check**, **Snooze** or **Dismiss**; the queue never loosens a gate, so an unknown stays out of the application queue until evidence is found.
3. **Packets ready for review.** Cover letter, answers with provenance, employer questions and the tailored CV. **Approve this exact content** is disabled while a question still blocks.
4. **Missing answers.** The employer's unanswered or ambiguous questions per packet. Answer them here (option questions offer the employer's exact options); tick *remember* to reuse an answer for later packets. Changing an answer changes the content hash, so an approved packet returns to `AWAITING_APPROVAL`.
5. **Awaiting submission.** Approved packets on the employer's official page, with the preview and assist commands.
6. **Attempts.** Owner-assisted attempts that were handed to you, uncertain attempts, and failed or manual-action packets. Resolve each with **I submitted it** or **I did not submit it**.

The **Funnel** tab shows where discovered jobs stop (duplicate, closed, unverified employer, India-ineligible, unknown eligibility, experience policy, strong match, packets prepared, awaiting approval) from the recorded gate evidence. The categories overlap; nothing in the funnel changes a gate.

If a strong, eligible job has no verified employer page, open the source listing, follow it to the employer's own application page and paste that URL into **Employer's application URL** on the job. Job boards, LinkedIn and Indeed are refused.

### Applying

* **Yourself:** open the employer page, apply, then record **Record an outcome → SUBMITTED** on the job (prevents duplicates and starts follow-up tracking).
* **Preview with the form assistant** (no submission possible):
  ```bash
  .venv/bin/python scripts/form_assist.py --application-id <ID>
  ```
  It opens the official page in a visible browser and cuts the browser off from the network before anything is filled. It then fills verified values and approved answers, disables the submit buttons and attaches nothing. Owner-only fields (consent, demographics) are listed for you. See `docs/CONTACT_FORM_AUTOMATION.md`.

## Owner-assisted submission (implemented, disabled)

`scripts/form_assist.py --application-id <ID> --assist --cv <approved CV>` reserves and hands over one attempt. **The assistant browser cannot submit anything**: its network is cut before any field is filled, even if you press Submit in it ([SECURITY.md](SECURITY.md#form-assistant-network-isolation)). It fills an offline reference copy and attaches the approved CV to it. You then open the official URL in **your own browser**, enter the same answers, attach the same CV and submit deliberately. Then record the outcome in the dashboard. It needs `ASSISTED_SUBMIT_ENABLED=true`, `DRY_RUN=false`, the emergency stop off, the daily cap not reached, your approval of that exact packet and a currently verified employer identity. The submission ledger then enforces:

| Rule | How |
|---|---|
| Canonical posting | One active claim per posting key; a second packet for the same posting is refused (`duplicate_posting`). |
| Live employer identity | At approval, at reservation and again at the hand-off, the employer's identity is re-read from the identity registry, never from saved gates or the approval. Expired, revoked, replaced or missing links fail closed (`identity_not_verified`), and so does an application URL that is not on a domain or ATS board verified for the employer now. Such packets leave **Applications awaiting submission** and appear under **Employer identity**. |
| Reservation before any action | A durable attempt row (`reserved`) is written before the form is touched; any stop before the hand-off releases it. |
| Vacancy re-check | The posting is re-verified as open within 15 minutes before the reservation and again at the hand-off. |
| Exact content | The reservation and hand-off compare the packet's content hash with the approved hash. |
| Hand-off before upload | The hand-off is committed before the CV is attached to the offline copy or the attempt is handed to you. |
| Uncertain is terminal for retries | After the hand-off the assistant reports `uncertain`: it cannot see whether you submitted. A hand-off whose lease expires (crash) becomes `uncertain` too. It blocks any new attempt for that packet and posting until you resolve it. |
| Owner confirmation | Only **I submitted it** in the dashboard marks the packet SUBMITTED, with an audit record of who confirmed it, when, the attempt and the page evidence. **I did not submit it** revokes the approval. |
| Emergency stop / withdrawal | Release a reserved attempt; a handed-off attempt is marked for your resolution (it may already have been submitted). |

With the default settings the API refuses to reserve, so only preview runs. LinkedIn/Indeed automation, CAPTCHA/MFA bypass and unrelated forms are never used.

## Outreach emails

Drafted only when the role is relevant, passed quality checks, is not rejected or dismissed and fails no hard gate. An email about a specific vacancy also needs confirmed India eligibility, a passing candidate policy with no review items and a verified-open employer posting: a review decision never authorises outreach. A speculative enquiry (only where the employer publicly invites one) may leave just the role's India eligibility and engagement unresolved. A recruitment contact must be **published by the verified employer** — by the hierarchy: recruitment email → careers contact → talent acquisition → recruiter → founder/CTO → recruitment form. The address must be on a verified employer domain, or (for contacts found by company research) the page it was found on must be on the verified domain or board; a contact taken from a job listing counts only if its address is on a verified domain. Both outreach modes need the verified employer identity, and the same recipient rule is re-checked from the database when an email is sent. Addresses are never guessed. Each email quotes the company's own words and your CV; see `docs/GMAIL_SETUP.md` for drafts and sending.

## Outcomes and follow-ups

Record INTERVIEW / OFFER / REJECTED / CLOSED on the job. After a confirmed submission or sent email, one follow-up draft is scheduled after 7 business days (`FOLLOW_UP_AFTER_DAYS`, `MAX_FOLLOW_UPS`). No follow-up is prepared after a reply, rejection, closure or recorded outcome.
