# Automatic submission: threat model and design (draft for independent review)

**Status (2026-12-14):** design only. The auto-submitter is **not built**; `AUTO_SUBMIT_ENABLED`
stays `false`. Codex reviewed this design; its findings are listed at the end with what is
done and what is still open. The verifier it depends on is built and running in shadow mode.
Companion document: [VERIFIER_DESIGN.md](VERIFIER_DESIGN.md).

**Owner decision (2026-12-08):** applications may eventually be submitted without a per-item
human click, but only:
- through a subsystem that is separate from the offline form assistant;
- after this threat model and the code are independently reviewed;
- after shadow mode meets measured exit criteria (section 9).

Until then the owner-assisted flow (`docs/APPLICATION_WORKFLOW.md`) is the only way an
application is sent, and the owner clicks Submit in their own browser.

---

## 1. What "automatic submission" means here

| In scope | Out of scope (never automated) |
|---|---|
| Submitting a prepared, verified packet to the employer's **own public application form** on a supported ATS (Greenhouse, Lever and Ashby first) | LinkedIn and Indeed (Easy Apply or otherwise) |
| Attaching the tailored CV and answering the form's questions from verified facts and owner-saved answers | Any form behind a login, an account creation step, MFA or SSO (Workday, iCIMS, Taleo and similar) |
| Recording the attempt and confirming it through the ATS response and the confirmation email | Any form with a CAPTCHA, a bot-detection token, a proof-of-work or a JavaScript-generated value |
| | Multi-page wizards, assessments, video or voice questions |
| | Recruiter emails and contact forms (their own subsystems and reviews) |

## 2. Feasibility: the finding that shapes this design

The submit APIs that Greenhouse, Lever and Ashby document are meant for **employers**. Each one
needs the employer's own API key (for example, the Greenhouse Job Board API's application POST,
Lever's postings apply endpoint, and Ashby's `applicationForm.submit`). A candidate cannot use
them. Lever's and Ashby's public posting APIs also do not expose the application questions
(`job_hunter/ats_adapters/lever.py` and `ashby.py` return `"unavailable"`).

So the only route open to a candidate is the employer's **public web form**: the same HTTP
request a browser sends when a person clicks Submit. Whether that request can be built without
running the page's JavaScript is an empirical question that **Phase 0 answers first**. Phase 0
runs `scripts/form_assist.py --inspect-only` on about 20 real postings and records, per form:
- CAPTCHA or bot token;
- whether a JavaScript-generated or server-issued token is needed;
- single page or multi-step;
- the custom questions it asks.

**Kill criterion.** If no measured form accepts a plain request without a token or CAPTCHA,
automatic submission is **not built**. The owner-assisted flow stays the product. This is an
acceptable outcome, not a failure.

## 3. Assets to protect

1. **The candidate's reputation:** no application to the wrong employer, an ineligible role, a
   closed posting, the same posting twice, or with a false claim.
2. **The candidate's personal data** (CV, phone, email, links): sent only to the verified
   employer, only the fields the form needs, and never to any other host.
3. **The owner's control:** the emergency stop, the daily cap and the shadow/live switch must
   win over everything else, including a run already in progress.
4. **The audit trail:** every attempt is recorded *before* anything leaves the machine and is
   never deleted. The owner can always see what was sent, where and why.
5. **Employer and platform terms:** no CAPTCHA bypass, no anti-bot evasion, no scraping of
   logged-in content, and rate limits respected.

## 4. Architecture

A new package, `job_hunter/auto_submit/`, isolated from `job_hunter/browser/`:

```mermaid
flowchart LR
    P[Approved packet<br/>APPROVED, packet hash H_p] --> B[Request builder<br/>deterministic, no LLM]
    S[Form spec<br/>Phase 0 capture or live GET] -->|untrusted| B
    B -->|SubmissionRequest, request hash H_r| V[Independent verifier<br/>VERIFIER_DESIGN.md]
    V -->|VerificationRecord pass, H_r, ≤10 min| A[PolicyApprover policy:v1<br/>Approval on H_r]
    A --> L{Locked commit<br/>all gates re-checked<br/>state = sending}
    L -->|exactly one request| T[Transport<br/>the only writing network code]
    T --> R[Outcome: submitted_unconfirmed / uncertain]
    R --> G[Gmail read-only<br/>confirmation email]
    G --> C[confirmed]
    L -. shadow mode .-> SH[ShadowTransport<br/>records, sends nothing]
```

| Module (proposed) | Responsibility | May use the network? |
|---|---|---|
| `auto_submit/request.py` | `SubmissionRequest`: frozen method, URL, headers, ordered fields, file bytes and their SHA-256; `canonical_bytes()`; `request_sha256` | no |
| `auto_submit/builder.py` | Builds the request from the packet and a validated form spec; returns a request or a hold with reasons | no |
| `auto_submit/policy_approver.py` | Deterministic policy (section 6.4); records an `Approval` with `actor="policy:v1"` on the request hash | no |
| `auto_submit/transport.py` | `send_once(request)`: one HTTPS request, no redirects; **the only code in the package that sends** | yes (one request) |
| `auto_submit/submitter.py` | `submit_once(session, application_id)`: the single entry point; orchestrates reserve → verify → approve → locked commit → send → record | through `transport` only |
| `auto_submit/shadow.py` | `ShadowTransport` (records the request instead of sending it) and `shadow_report()` (exit criteria) | no |

**Hard isolation rules, each enforced by a test:**
- `job_hunter/auto_submit/` never imports `job_hunter.browser`, Playwright or any LLM client.
- `job_hunter/browser/network_guard.py` and `form_assistant.py` are unchanged by this work. A test
  pins their hashes and fails if they change in the same change set.
- `transport.send_once` is called from exactly one place: `submitter.submit_once`.
- No module outside `auto_submit/` imports `transport`.

## 5. The request that is approved is the request that is sent

### 5.1 Building it

- **The destination is computed, never copied from a page.** The builder derives the form
  action from `(provider, board slug, posting id)`, using a per-provider template and host
  allowlist (`job_hunter/sources/ats.py`: `GREENHOUSE_HOSTS`, `LEVER_HOSTS`, `ASHBY_HOSTS`). The
  board slug must be a board verified for the employer **now**
  (`application_attempts.current_identity_problems`), and the posting id must equal the one in
  the packet's verified application URL (`ats.extract_posting_id`). A form whose action attribute
  points elsewhere is a hold, not a redirect to follow.
- **Field names come from an allowlist per provider.** Standard fields map to concepts
  (`ats_adapters/base.py`: `STANDARD_FIELDS`, `concept_for`). Custom questions are accepted only
  if the packet holds an answer that passed `ats_adapters.base.propose_answers`. Hidden fields
  are not copied unless the provider entry names them and fixes their format. Any required field
  without a verified value is a hold (existing `BLOCKING_STATUSES`). Compliance and demographic
  questions (`COMPLIANCE_FIELDS`, `OWNER_ONLY_CONCEPTS`) are owner-only, so the packet is held.
- **Values come only from verified sources:**
  - `candidate_facts.verified_value` and `verified_candidate_snapshot`;
  - owner-saved answers (`ats_adapters.base.saved_answer`);
  - the tailored CV that passed `cv_tailor.verify_tailored_cv`;
  - a cover letter that passed `truth.validate_cover_letter`.

  Nothing from the job description, the employer's page or an API response becomes a field
  value.
- **The CV is read once.** Its bytes and SHA-256 go into the request object. The transport sends
  those bytes from memory and never re-reads the file.
- **Headers are fixed:** a constant `User-Agent` naming the tool, `Content-Type` and
  `Content-Length`. No cookies, no `Referer` copied from pages, no credentials.

### 5.2 Binding it

`request_sha256` is the SHA-256 of `canonical_bytes()`: method, URL, headers, the ordered field
list with values, and the attachment's name, type and SHA-256. The request also embeds the
packet hash `H_p` (`api._application_content_hash`), so a change to the packet changes both
hashes. The verifier record, the policy approval and the ledger reservation all name the same
`request_sha256`. The transport recomputes it from the object it is about to send, and refuses
on a mismatch.

### 5.3 Server-issued tokens

**v1 does not support forms that need a server-issued token** (a CSRF token, a session cookie
from a prior GET, or an anti-bot token). Including one would mean sending a value nobody
approved, so such forms are held for the owner. If Phase 0 shows that most otherwise eligible
forms need only a plain CSRF token, a v2 design with a single typed token slot is written and
reviewed separately. It would allow one GET of the same URL, one value matching a strict format
from one named field, and that slot excluded from the hash by a documented rule.

## 6. Gates, in the order they run

`submitter.submit_once` runs these steps. Any failure stops the run and holds the packet with
reasons; nothing is retried automatically.

1. **Mode and switches.** The run needs `AUTO_SUBMIT_ENABLED=true` and `AUTO_SUBMIT_MODE`
   (`shadow` or `live`), plus `DRY_RUN=false` for live. The emergency stop must be off
   (`PermissionGuard.emergency_stop_active`).
2. **Packet state.** The packet must be `APPROVED` and not withdrawn
   (`PermissionGuard.entity_state_reasons`), on an official channel
   (`application_attempts.OFFICIAL_CHANNELS`), and not already submitted.
3. **Reserve** (`application_attempts.reserve_attempt` pattern, `mode="auto"`), inside
   `run_locked`:
   - one active attempt per packet and per posting (partial unique indexes on
     `application_attempts`);
   - the posting claim (`ensure_posting_claim`);
   - no submission elsewhere (`posting_submitted_elsewhere`);
   - **no attempt to the same employer in 30 days** (new check, by `company_key`).
4. **Build** the request (section 5).
5. **Verify** independently (`VERIFIER_DESIGN.md`). This produces a `VerificationRecord` bound to
   `request_sha256`.
6. **Policy approval** (`PolicyApprover`, `actor="policy:v1"`). It approves only if **all** hold:
   - a passing verification for this exact `request_sha256` exists, completed within 10 minutes;
   - eligibility is `ELIGIBLE_CONFIRMED` with confidence ≥ 0.8, re-established by the verifier
     (`ELIGIBLE_CONTRACTOR` and `ELIGIBLE_EOR` go to the owner in v1);
   - the score is ≥ 80, the role is an AI/ML target, and there are no disqualifiers;
   - the employer identity is verified now;
   - every question is answered from verified facts or saved answers;
   - the vacancy is open, checked within 15 minutes (`application_attempts.VACANCY_MAX_AGE`);
   - there was no application to the same employer in 30 days;
   - the auto-submit daily cap has room (`AUTO_SUBMIT_DAILY_LIMIT`, starting at **3**,
     separate from and lower than `applications_per_day`);
   - the emergency stop is off.
7. **Locked commit (time-of-use).** In **one** `run_locked` transaction:
   - re-run steps 1–3;
   - re-check that the verification and approval are still the latest records for this entity
     and still fresh;
   - count today's auto attempts against the cap;
   - set the attempt to `sending` with `sent_at`, an append-only event and an audit row.

   The commit happens **before** any byte leaves the machine.
8. **Send once** (`transport.send_once`), or `ShadowTransport` in shadow mode.
9. **Record the outcome** (section 7).

### 6.1 Approval actions must not alias

Today `permissions.APPROVAL_ACTION` maps `ASSISTED_SUBMIT` to `APPLICATION_SUBMIT`: the owner's
assisted-submit approval is stored as `action="application_submit"`. So
`PermissionGuard.check(APPLICATION_SUBMIT)` would accept an owner's approval of a **packet** as
approval of an automatic submission. Automatic submission therefore gets **its own action**
(`OutboundAction.AUTO_SUBMIT = "auto_submit"`), gated by `AUTO_SUBMIT_ENABLED`. It is approved
only by an `Approval` row with:
- `actor="policy:v1"`;
- `action="auto_submit"`;
- `content_sha256=request_sha256`.

An owner approval never satisfies it, and a policy approval never satisfies anything else. A
regression test asserts both directions.

### 6.2 `OUTBOUND_APPROVAL_REQUIRED`

It stays `true`. For `AUTO_SUBMIT` only, the recorded policy approval stands in for the human
click. This is the owner's documented decision, and it must be added to `AGENTS.md` and
`docs/SECURITY.md` in the same change that adds the action. Every other action keeps needing a
human approval.

## 7. Ledger states and crash safety

The attempt states for `mode="auto"` extend the existing ledger with an additive migration:

```
reserved ──build/verify/approve fail──▶ cancelled   (nothing sent)
reserved ──lease expires──────────────▶ expired     (nothing sent)
reserved ──locked commit──▶ sending ──2xx + success marker──▶ submitted_unconfirmed ──email──▶ submitted
                               │
                               ├──refused before sending (DNS, TLS, connection refused)──▶ not_submitted
                               └──timeout, reset after the request left, 5xx, crash, unknown──▶ uncertain
```

- **`sending` is committed before the request is sent.** A crash or kill after that commit
  always ends in `uncertain` (`recover_stale_attempts` pattern). It is **never retried**; the
  owner resolves it (`resolve_attempt`). The attempt keeps the packet's and the posting's slot
  until then (the existing `ACTIVE_ATTEMPT_STATES` rule extended to `sending`).
- **`not_submitted` is allowed only with proof** that nothing reached the server: no TCP
  connection, or a TLS failure before the request body. A timeout after writing the body is
  `uncertain`. When unsure, the state is `uncertain`.
- **Response bodies are untrusted.** Only the HTTP status and a fixed, per-provider success
  marker are read. Nothing from the body is shown to the owner or stored beyond its SHA-256 and
  length.
- **Confirmation.** `submitted_unconfirmed` becomes `submitted` when the Gmail read-only reader
  finds a confirmation email meeting all of these:
  - sent from the provider's sending domain;
  - naming the company and role;
  - received within 48 hours.

  If none arrives, the attempt stays unconfirmed, the owner is told, and nothing is resubmitted.
- **Daily counting.** `PermissionGuard.external_actions_today` must count `sending`,
  `submitted_unconfirmed`, `uncertain` and `submitted` auto attempts. The count and the commit
  happen inside the same lock, closing the check-then-act race between two workers.

## 8. Threats

The threat IDs are referenced by the tests in section 10.

| ID | Threat and scenario | Mitigation | Residual risk |
|---|---|---|---|
| **T1** | **Bypass.** A code path submits without every gate, for example a new endpoint calling `transport` directly, or a gate removed in a refactor | Single entry point; `transport` importable only by `submitter`; gates re-checked inside the locked commit; `PermissionGuard.check(AUTO_SUBMIT)` also requires a fresh verification and a policy approval on the same hash | A developer deliberately removing tests; mitigated by the Codex review gate |
| **T2** | **Wrong employer.** A job ad (from an aggregator or Naukri alert) links to an attacker's Greenhouse board named like the employer | The destination is computed from a board verified **now** in the identity registry (`current_identity_problems`, `ats_board_identity`); aggregator hosts refused (`vacancy.is_aggregator_url`); only owner-confirmed, trusted-configuration or derived links count (`vacancy.IDENTITY_VERIFIED_BASES`) | A compromised employer ATS account (out of scope) |
| **T3** | **Duplicate.** A retry, crash after send, replay, two workers, n8n firing twice, or a packet edited after submission so its hash differs | Partial unique indexes per packet and per posting; posting claims by canonical posting key (`postings.canonical_posting_key`), not by hash; `sending` committed before send; no automatic retry ever; 30-day per-employer rule; the reservation token is single-use | The same vacancy posted under two different posting ids; the per-employer 30-day rule catches it |
| **T4** | **Exfiltration.** Bytes leave for a host other than the approved one: redirects, a second request, proxy settings, DNS rebinding | One request; `follow_redirects=False` (a 3xx is `uncertain`, not followed); `trust_env=False` (no proxy from the environment); DNS resolved once, public addresses only (the `company_research` / `network_guard._is_public` pattern), connection pinned to that address with TLS verification of the expected host; no browser, no page JavaScript | A malicious ATS itself; accepted (it is the destination) |
| **T5** | **Over-sharing.** Fields the form did not ask for, or sensitive answers (demographics, consent, salary), are filled automatically | Only allowlisted fields the form asks for; compliance and consent questions are owner-only, so held; no "fill everything we know" | none known |
| **T6** | **Prompt injection.** Text in a job description, employer page, email or API response tries to steer what is sent | No LLM anywhere in the submit path; labels match fixed patterns only (`concept_for`); values come only from verified sources (5.1); page text never becomes a value, a URL or a decision | none known while the no-LLM rule holds |
| **T7** | **Hostile form spec.** A captured or fetched form has extra hidden fields, a different job id, or a changed action URL | Action computed, not copied; posting id cross-checked; hidden fields only when named and format-fixed in the provider entry; unknown required fields cause a hold | A provider changes its form; shown as holds, measured by the supervisor |
| **T8** | **False claims.** The CV, cover letter or answers claim something the candidate never said | The verifier re-runs the truth checks on the **decoded request** (exact outgoing strings), not on the packet (`verify_tailored_cv`, `validate_answers`, `validate_cover_letter`, `writing.check_claims`) | Errors in the source CV itself (owner's responsibility) |
| **T9** | **Attachment swap.** The CV file changes on disk between approval and send | Bytes read once and hashed into `request_sha256`; the transport sends from memory and recomputes the hash | none known |
| **T10** | **Stale truth.** The posting closed or its eligibility text changed after the agents ran | Verifier fetch within 10 minutes; vacancy open within 15 minutes; future-dated evidence refused (the existing 2-minute skew rule in `_vacancy_reasons`); `vacancy.trusted_now` as the clock | The posting closes between the check and the send (minutes); harmless |
| **T11** | **CAPTCHA or anti-bot.** A form adds a CAPTCHA or a bot token later | Detection is a hold; never solved, never retried with variations; one request per posting ever; at most 3 per day, spaced at least 20 minutes apart; one per employer per 30 days | none known |
| **T12** | **Platform terms.** A provider's terms forbid automated submissions | Each provider entry in the allowlist records `terms_reviewed_at` and the terms URL; a provider without a recorded review is not enabled; the review is the owner's decision | Terms change; re-review every 90 days (the entry expires) |
| **T13** | **Secrets and personal data in logs** | Logs and audit rows hold hashes, field names and lengths, never values; the stored request is under `data/private/` with mode 0600 | Local disk compromise (out of scope) |
| **T14** | **Emergency-stop race.** The owner presses stop while a submission is in flight | Stop checked inside the locked commit; after the commit one request may still leave, which is documented and shown as "1 in flight"; today the n8n preflight already blocks a run while the stop is on, and `scheduled_scan` returns 423 | At most one request after a stop |
| **T15** | **Lost audit.** A crash loses the record of what was sent | Events appended and committed before sending; the request object stored before sending; `uncertain` on recovery; the live database backed up before deployment (`db_backup`) | Disk loss (backups) |
| **T16** | **Switch tampering.** Someone sets `AUTO_SUBMIT_MODE=live` before the exit criteria are met | Live mode is refused in code unless a go-live record exists that names a `shadow_report()` result hash meeting every criterion and the Codex review reference; the n8n preflight and the dashboard show the mode | A person editing the database directly (out of scope) |
| **T17** | **Policy too permissive** (a bug in `PolicyApprover`) | Conservative thresholds; shadow mode with **every** proposal reviewed by the owner; disagreement between policy and verifier is a hold | Rare cases outside the sample; mitigated by the 3/day cap |
| **T18** | **Common-mode failure.** The verifier shares a bug, cache or source with the agent it checks | `VERIFIER_DESIGN.md` §3: fresh fetch from the employer, its own parser and its own stricter rules, no reuse of agent conclusions | Shared HTTP transport code; small and reviewed |
| **T19** | **Wrong candidate data** (an old phone number, an unverified link) | Only fields with recorded provenance (`candidate_facts.field_source`); `unverified_fields` non-empty for a needed field causes a hold | The owner's own confirmed data is wrong |
| **T20** | **Concurrency.** API, CLI and n8n run the submitter at once | `run_locked` (SQLite `BEGIN IMMEDIATE`); unique indexes; a single submitter run at a time (a lock row with a lease); cap counted in the lock | none known |

## 9. Shadow mode and going live

**Shadow mode runs the whole pipeline with `ShadowTransport`.** It builds, verifies and
policy-approves each request, then records it and sends nothing. Each proposal appears in a
"Shadow decisions" workbook sheet and the dashboard with:
- the request (values shown to the owner only);
- the verifier record and the policy's reasons;
- a review field for the owner's decision.

**Going live is refused in code until `shadow_report()` shows all of these.** It computes them
from the database, not from notes:

| Criterion | Computed from |
|---|---|
| ≥ 50 evaluated opportunities | Policy decisions (approve or hold) with reasons |
| 0 false-positive India-eligibility decisions in the reviewed sample | Owner reviews marking a policy-approved proposal "ineligible" |
| 0 unsupported candidate claims | Truth-check failures found by the owner after the policy approved |
| 0 duplicate attempts | Proposals for a posting or employer already attempted |
| Every proposal reviewed | The count of unreviewed proposals must be 0 |
| Crash-recovery drill passed | Recorded drill: a kill after `sending` → `uncertain`, no second request |
| Emergency-stop drill passed | Recorded drill: stop before the commit → no request |
| Codex review of the code done, findings fixed | A review reference recorded with the go-live decision |

**The n8n safety preflight needs a change first.** The preflight in
`n8n/workflows/daily-discovery.json` blocks the whole daily run when `auto_submit_enabled` is
true. Before shadow mode starts, it must read the mode: shadow allowed, live only with a valid
go-live record. Otherwise turning shadow mode on stops discovery.

If there are not enough eligible jobs, shadow mode continues, however long that takes. Live
starts at 3 per day. The cap rises only after another clean, measured window, by the owner's
decision.

**Circuit breakers** (Supervisor, Phase 3) set the emergency stop automatically on any of:
- 2 consecutive `uncertain` or failed sends;
- a confirmation email for a job the system did not submit;
- a confirmation mismatch;
- a verifier hold rate above twice its 7-day median.

## 10. Adversarial tests (`tests/test_auto_submitter_isolation.py`)

All tests run against a local fake ATS (as in `tests/test_browser_network_isolation.py`) that
records every connection and byte. They never touch the network or the live database.

1. Happy path: exactly one request, byte-identical to `canonical_bytes()` of the approved request,
   to the approved host and path. (T1, T4)
2. Each gate in section 6 made false in turn: no request, and a hold with that reason. (T1)
3. A verification for another hash, an older one (11 minutes), a future-dated one, or a hold
   recorded after a pass: no request. (T1, T10)
4. An owner `application_submit` approval only: no request. A policy approval used for
   `ASSISTED_SUBMIT` or `EMAIL_SEND`: refused. (§6.1)
5. Run twice, replay the token, two threads at once, or crash after `sending` and run again:
   one request at most, and the state is `uncertain`. (T3, T20)
6. Packet or CV edited after approval: refused (hash mismatch); the CV file swapped after build:
   the bytes sent are the approved ones, or refused. (T9)
7. The fake ATS answers 301, 302 or 307: not followed, `uncertain`, no second connection. (T4)
8. `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY` set in the environment: ignored; DNS answers with
   127.0.0.1, 10.x, 169.254.x or `::1`: refused before connecting. (T4)
9. Form spec with an extra hidden field, a changed action URL or another posting id: hold,
   nothing sent. (T7)
10. Injection strings in the job description, form labels and response body: no effect on the
    request; nothing from the body stored or shown. (T6)
11. CAPTCHA or token markers in the spec: hold. (T11)
12. Emergency stop set between verification and the locked commit: no request. (T14)
13. Cap of 3 with 5 eligible packets and 2 workers: exactly 3 requests. (T20)
14. Shadow mode: zero connections to the fake ATS, and the proposal recorded. (§9)
15. Import graph: `auto_submit` never imports `job_hunter.browser`, Playwright or LLM clients;
    only `submitter` imports `transport`; the offline browser files are unchanged. (§4)

## 11. Alternatives considered and rejected

| Alternative | Why rejected |
|---|---|
| Reuse the offline `LockedBrowser` and let it send | Forbidden by the owner and `AGENTS.md`. Its safety rests on having no network. |
| A second, online browser that runs the employer page's JavaScript and clicks Submit | The page's scripts can send arbitrary requests to arbitrary hosts. What is sent cannot be bound to an approved hash. It invites anti-bot and CAPTCHA conflicts. Not for v1. |
| The ATS partner or submit APIs | They need the employer's API key (section 2). |
| An LLM agent that reads the form and fills it | Prompt injection from untrusted pages (T6); not deterministic; cannot be bound to a hash before it acts. |

## 12. Questions for the reviewer

1. Is the 10-minute verification window short enough, given the 15-minute vacancy window?
2. Is "one request, no retry, `uncertain` on any doubt" safe against an ATS that accepts the
   request but answers 5xx? It would leave the owner to resolve it, and is that the right cost?
3. Should the 30-day per-employer rule also count owner-assisted and email applications? (The
   draft says yes.)
4. Is the proposed import-graph enforcement strong enough, or should `transport` run in a
   separate process with its own allowlist (a deny-by-default egress proxy, like
   `network_guard.EgressProxy` but allowing exactly one host and one request)?
5. Where would you expect the false positives in India eligibility to come from? The verifier's
   stricter rule set is meant to catch them.

---

## 13. Codex review findings (2026-12) and status

| Finding | Status |
|---|---|
| **P0-1** The final commit must re-check every gate, inside the lock | **Open** (submitter not built). The verifier gate already runs inside `PermissionGuard.check`, which reservation, hand-off and email dispatch call; the submitter must call it inside its locked commit. |
| **P0-2** Eligibility needs role-level evidence; negative evidence wins; a careers FAQ never overrides | **Done in the verifier** (see VERIFIER_DESIGN.md, Implementation). |
| **P0-3** An uncertain attempt stays blocked | **Done**: counted as possibly submitted by the verifier; two failed or uncertain attempts in a row trip the supervisor's emergency stop. |
| **P0-4** Hash the exact HTTP bytes | **Partly**: the verifier hashes the raw ATS response it used. Hashing the exact outgoing request is part of the submitter (open). |
| **P1-4** Field values must match exactly | **Done** (`verification.checks.exact_answer_problems`). |
| **P1-5** Validate the raw posting: exact id, board, title, open | **Done** (`verification.postings`). |
| **P1-6** Clock rollback | **Done** in the verification gate (high-water mark). The submitter's own leases need the same guard (open). |
| **P1-7** Deny-by-default egress | **Partly**: the verifier fetches only public HTTPS addresses without redirects. A process-level egress allowlist for the submitter is open. |
| **P2-1, P2-2** | **Open**; to be handled with the submitter. |

Codex also noted that proving automatic submission safe may need a sandbox ATS (a test board the
employer side controls); without one, shadow mode can only measure the decisions, not the request.

