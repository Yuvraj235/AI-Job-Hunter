# Independent verifier: design (draft for independent review)

**Status (2026-12-14):** built and running in **shadow mode** (see "Implementation" at the end);
the mandatory gate is wired into `PermissionGuard.check`. Every outbound switch stays off. The
code still needs its independent review (Codex or another reviewer) before any live use.

**Owner requirement (2026-12-08):** the verifier must:
- independently retrieve:
  - the official vacancy;
  - the exact eligibility quote;
  - the vacancy status;
  - the ATS destination;
  - duplicates;
  - the candidate facts;
- **hold** anything it cannot establish;
- be **mandatory immediately before every external action**.

## 1. Principles

1. **Claims are not evidence.** What the researcher, filter and packet agents stored (the job's
   eligibility result, application gates, research, identity snapshot) is a *claim to check*.
   Evidence is only what the verifier itself fetched or read from a root of trust in this run.
2. **Fail closed.** Each check ends `established`, `not_established` or `contradicted`. The
   verdict is `pass` only when every required check is `established`. Anything else holds the
   item for the owner, with the reasons.
3. **Bound to the exact content.** A verification covers one item, one action and one content
   hash: the request hash for automatic submission, the packet hash for assisted submission, the
   message hash for email. It is useless for anything else.
4. **Fresh.** It is valid for 10 minutes and must be the latest record for that item. A newer
   `hold` cancels an older `pass`.
5. **Independent.** The verifier has its own retrieval, its own parsing and its own (stricter)
   rules. It does not import the agents it checks. Disagreement with an agent is a hold, and it
   is counted, because that is how shadow mode measures false positives.
6. **No LLM.** v1 is deterministic code only. Untrusted text is compared and matched, never
   interpreted as instructions.

## 2. Where it runs

The verifier is a runtime component in a new package, `job_hunter/verification/`. Its contract
goes in `agents/contracts.py` (`VerificationRequest`, `VerificationResult`), and every run is
logged in `agent_tasks`. It is called by:

| Action (`permissions.OutboundAction`) | Who calls it | Content hash it binds to |
|---|---|---|
| `AUTO_SUBMIT` (new) | `auto_submit.submitter.submit_once` | `request_sha256` |
| `ASSISTED_SUBMIT` | `application_attempts.handoff_attempt` (before the hand-off) | packet hash (`api._application_content_hash`) |
| `EMAIL_SEND` | `email_dispatch.begin_dispatch` | message hash (`api._outbound_message`) |
| `FOLLOW_UP_SEND` | the follow-up sender | message hash |
| `CONTACT_FORM_SUBMIT` | the contact-form submitter (not built) | submission hash |

**Enforcement is in `PermissionGuard.check`, not in the callers.** For every action in
`EXTERNAL_ACTIONS`, `check` also requires `require_fresh_verification(...)`, so a caller that
forgets to verify is refused. All these actions are off today, so wiring the check in changes no
current behaviour. Tests assert the refusal for each action.

## 3. Independence rules (enforced by tests)

- `job_hunter/verification/` does not import `job_hunter.agents.*`, `job_hunter.orchestrator`,
  or `policy.classify_india_eligibility`. An import-graph test checks this.
- **No cached evidence.** The verifier never reads `settings.evidence_dir`, stored research
  pages, or a job's stored `metadata_json` as proof. It uses its own HTTP client instance with
  `Cache-Control: no-cache` and no shared connection pool or cookies.
- **It does not use the discovery source.** A job found on Adzuna, Remotive, a Naukri alert or
  any aggregator is verified on the **employer's own** ATS API or domain. An aggregator URL is
  never evidence (`vacancy.is_aggregator_url`).
- **Shared code is limited to roots of trust and transport,** both small and reviewed:
  - the employer identity registry, which records owner-confirmed or trusted-configuration
    links (`employer_identity.identity_snapshot`, `application_attempts.current_identity_problems`);
  - the SSRF-safe fetch (public addresses only, bounded size and time, same-site redirects).
- **Its rules are written separately and are stricter than the filter's** (section 4.2). It is
  a second implementation, not a re-run of the first.

## 4. The checks

Every check records its evidence in the `VerificationRecord` (section 5).

### 4.1 Official vacancy

| | |
|---|---|
| Claim checked | The packet's application URL is the employer's official posting |
| Retrieval | Fetch the posting from the provider's public posting API, using the board and posting id taken from the packet URL (`ats.detect_ats_details`, `ats.extract_posting_id`). For a non-ATS employer careers page, fetch that page from a domain verified for the employer now |
| Established when | The fetch returns the posting, the employer identity is verified now for that board or domain, and the title on the fetched posting matches the packet's title after normalisation |
| Not established | Network error, 5xx, rate limit, unknown provider, no posting id, identity not verified now |
| Contradicted | The posting belongs to another board or company, or the title differs |

### 4.2 India eligibility: the exact quote, re-established

| | |
|---|---|
| Claim checked | `ELIGIBLE_CONFIRMED` (or another status), with `evidence_quote`, `evidence_url` and `confidence` |
| Retrieval | Re-fetch `evidence_url`. It must be the posting fetched in 4.1, or a page on a domain verified for the employer now. Extract the text and normalise it (NFKC, collapsed whitespace, casefold for matching) |
| Established when | (a) The stored quote appears **verbatim** (after normalisation) in the fresh text. (b) The verifier's own positive rule matches that quote: India, or an explicitly worldwide or anywhere scope, named in a sentence about who can apply or where the work is done. (c) **No** negative pattern appears anywhere on the fresh page: country-only or authorisation-only wording, relocation, "US only" and similar exclusions, or a region list that excludes India |
| Not established | Quote not found, page changed, evidence on a non-verified domain, ambiguous region wording |
| Contradicted | A negative pattern is found, or the fresh page lists countries without India |
| v1 scope | Only `ELIGIBLE_CONFIRMED` can pass for automatic actions. `ELIGIBLE_CONTRACTOR` and `ELIGIBLE_EOR` are always held for the owner |

The verifier's patterns live in its own module (`verification/eligibility_rules.py`) and start
from a short, conservative list. Any sentence they do not clearly understand is a hold, so the
verifier holds more often than the filter. Every disagreement (the filter says confirmed, the
verifier cannot establish it) is recorded. Owner reviews in shadow mode turn those into the
"false-positive eligibility" number.

### 4.3 Vacancy status

| | |
|---|---|
| Retrieval | The same fresh fetch as 4.1 (`ats.verify_vacancy` semantics: 404 on a posting endpoint, or a posting absent from a loaded board, means closed) |
| Established when | Open, checked by this run, timestamp not in the future by more than 2 minutes (`vacancy.trusted_now`) |
| Not established | Network failure: `unknown` is never treated as open |
| Contradicted | Closed |

### 4.4 Destination

| | |
|---|---|
| For submissions | The request's host, path, board slug and posting id are recomputed from the verified board (identity registry, read live) and compared with the request. The host must be on the provider allowlist (`ats.GREENHOUSE_HOSTS`, `LEVER_HOSTS`, `ASHBY_HOSTS`) |
| For emails | The recipient address must appear **verbatim on a page the verifier fetches now**, from `evidence_url`, on a domain verified for the employer now. This adds a live re-check to `email_dispatch.recipient_reasons`, which today trusts the stored `evidence_url` |
| Contradicted | Any mismatch, or an address not found on the page |

### 4.5 Duplicates

Read from the database inside the same locked transaction that records the verdict:

- any attempt for the same canonical posting key (`postings.canonical_posting_key`) in state
  `submitted`, `sending`, `submitted_unconfirmed`, `uncertain` or `handed_off`;
- any attempt or sent email to the same employer (`employer_identity.company_key`) in the last
  30 days;
- the active posting claim held by another packet (`application_attempts.active_claim`);
- application statuses `SUBMITTED` or `REPLY_RECEIVED`, and the job's pipeline status;
- **Gmail confirmations and replies** (read-only ingestion): a confirmation or reply for this
  employer in 30 days. Until read-only Gmail is connected, this sub-check is
  `not_established`. That holds every **live** automatic action but is allowed in shadow mode,
  where nothing is sent.

### 4.6 Candidate facts

Run on the **exact outgoing content**: the decoded request fields and attachment for a
submission, the MIME message for an email. Not on the packet object.

- Every field value must equal a verified fact (`candidate_facts.verified_value`, with its
  `field_source` recorded) or an owner-saved answer (`ats_adapters.base.saved_answer`). Any
  needed field listed by `candidate_facts.unverified_fields` causes a hold.
- The attached CV's bytes must hash to a `TailoredCV` whose `verify_tailored_cv` result passes
  when re-run now against the current source CV (`cv_tailor.verify_tailored_cv`).
- Cover letter, answers and email body: `truth.validate_application_truth`,
  `truth.validate_answers`, `truth.validate_outreach`, and `writing.check_claims` with the
  verifier's own freshly fetched pages as the allowed sources. A company fact quoted in outreach
  must appear verbatim on a page fetched in this run.
- The candidate's location and policy: India-based, no relocation (`RELOCATION_ENABLED=false`),
  and the English-only rule.

These are the same truth functions the agents use, a deliberate exception to section 3: they
check the candidate's own data, not the employer, and they are the single tested definition of
"supported claim". To limit common-mode risk, the verifier runs them on the outgoing bytes and
adds the field-level provenance check.

## 5. `VerificationRecord` (additive Alembic migration)

```
verification_records
  id                 integer primary key
  entity_type        text      -- "application"
  entity_id          text
  action             text      -- OutboundAction value
  content_sha256     text      -- request / packet / message hash this verdict covers
  packet_sha256      text      -- the packet hash, for cross-reference
  verdict            text      -- pass | hold | reject   (CHECK constraint)
  reasons            json      -- [{check, status, reason}]
  checks             json      -- per check: status, evidence_url, quote, fetched_at,
                               --            http_status, response_sha256, bytes, rule_id
  verifier_version   text      -- bumped on any rule change; older records never pass
  started_at, completed_at, expires_at   timestamptz  -- expires_at = completed_at + 10 min
  actor              text      -- "verifier:v1"
```

- **Append-only.** Rows are never updated or deleted (code-level, plus a test). A hold or reject
  recorded later wins over an earlier pass.
- **Verdicts:**
  - `reject` when a check is `contradicted` (closed, ineligible, duplicate, mismatched
    destination). The packet moves to a terminal or needs-review state, and its approvals are
    revoked (`permissions.revoke_approvals`).
  - `hold` when something is `not_established`. The packet goes to the owner's decision queue
    with the reasons.
  - `pass` when everything is `established`.
- **Evidence stored:** hashes, URLs, the matched quote (at most 500 characters), HTTP status and
  timings. Full fetched pages are not kept. Personal data in the record is limited to field
  names and hashes.

### 5.1 The gate

```python
def require_fresh_verification(session, *, action, entity_type, entity_id, content_sha256,
                               now) -> list[str]:
    """[] when the latest verification record for (entity, action) is a pass for exactly this
    content hash, by the current verifier version, completed at most 10 minutes ago and not
    more than 2 minutes in the future. Otherwise the reasons."""
```

It is called by `PermissionGuard.check` for every external action, and again inside the locked
transaction that commits `sending` (auto-submit), `handed_off` (assisted) or the email hand-off.
The time-of-check and time-of-use are therefore the same transaction.

## 6. Failure handling

- **Bounded fetch retries:** 2 attempts with backoff, then `not_established`. Decisions are
  never retried to "get a pass".
- **Size and time limits** per fetch, following the existing company-research limits (45 s
  budget, at most 6 pages per item, public addresses only, same-site redirects only).
- **robots.txt and the source's terms are respected.** A page the verifier may not fetch cannot
  be evidence, so the item is held.
- **Visibility.** Holds and rejects appear in the dashboard's decision queue with the check
  name and reason, and in the workbook's "Shadow decisions" sheet.
- **Supervisor.** A hold rate above twice its 7-day median, or verifier errors on more than 50 %
  of items in a run, trips the circuit breaker (emergency stop) and alerts the owner.

## 7. Measuring it in shadow mode

`auto_submit.shadow.shadow_report()` (and its email twin) reads verification records and owner
reviews to compute:
- agreement between the filter and the verifier;
- holds by check and reason;
- **false-positive eligibility:** policy-approved proposals the owner marked ineligible;
- **unsupported claims:** proposals the owner found with a claim the checks missed;
- duplicates caught;
- the time from verification to send.

These numbers decide the go-live criteria in the threat model (§9). They are not estimates.

## 8. Tests (`tests/test_verifier.py`, `tests/test_verification_gate.py`)

Against local fake ATS and employer servers only; no network; temporary databases only.

1. Each check: established, not established (timeout, 5xx, 429, robots disallow) and
   contradicted (closed, 404, wrong board, title mismatch).
2. Eligibility:
   - the quote is missing from the fresh page: hold;
   - the quote is present but a "US only" or "must be authorised to work in the UK" sentence
     is elsewhere on the page: reject;
   - a region list without India: reject;
   - an "anywhere" perk sentence that is not about eligibility (`policy.PERK_ANYWHERE_RE` style):
     hold;
   - the quote exists only on an aggregator page: hold.
3. The stored job metadata says `ELIGIBLE_CONFIRMED` but the fresh page says otherwise: the
   verifier does not pass. (Claims are not evidence.)
4. Destination: the request host differs from the verified board, the posting id is changed,
   or the identity link was revoked a minute ago: reject or hold.
5. Duplicates: a posting already `uncertain`, an email to the same employer 29 days ago, a
   posting claim held by another packet: reject. Gmail check unavailable: hold in live, allowed
   in shadow.
6. Candidate facts:
   - an outgoing field value differs from the verified fact by one character: hold;
   - the CV bytes do not match a verified `TailoredCV`: hold;
   - an outreach quote not on any freshly fetched page: hold.
7. The gate:
   - the wrong hash, a different action, 10 min 1 s old, from the future, an older verifier
     version, or a newer hold recorded after a pass: refused;
   - every `EXTERNAL_ACTIONS` member refused without a record.
8. Independence: the import-graph test; no reads of `evidence_dir`; a fake discovery-source
   server is never contacted by the verifier.
9. Injection strings in fetched pages: no change in the verdict logic beyond pattern matches;
   nothing executed or followed.

## 9. Questions for the reviewer

1. Is the verifier independent enough while it shares the identity registry and the truth
   functions? What else should be duplicated rather than shared?
2. Should the eligibility rule set be allowed to *pass* things the filter held? The draft says
   no: the verifier can only confirm or hold, never upgrade.
3. Is "`not_established` for Gmail holds every live action" too strict before Gmail read-only is
   connected? (Intended: yes, nothing goes live before it exists.)
4. Is 10 minutes the right validity window, and should it shrink for automatic submission?

---

## Implementation (2026-12-14)

| Part | Where |
|---|---|
| Own fetch: public HTTPS only, no redirects, no cookies, size and time bounded | `job_hunter/verification/fetch.py` |
| Own eligibility rules (positive quote, exclusions, location) | `job_hunter/verification/eligibility_rules.py` |
| Raw posting from the Greenhouse, Lever and Ashby public APIs, exact id and board | `job_hunter/verification/postings.py` |
| The six checks (4.1–4.6) | `job_hunter/verification/checks.py` |
| Append-only records and `require_fresh_verification` | `job_hunter/verification/records.py`, migration `20261214_08` |
| One run for one packet | `job_hunter/verification/verifier.py` |
| Shadow runs and the exit-criteria report | `job_hunter/verification/service.py` |
| Gate | `PermissionGuard.check` adds `require_fresh_verification` for every external action |

API: `POST /api/v1/applications/{id}/verify` (owner, `shadow` or `live`),
`GET /api/v1/applications/{id}/verifications`, `POST /api/v1/verification/shadow-run` (n8n),
`GET /api/v1/verification/shadow-report`, `POST /api/v1/verification/shadow-review` (owner).

How the Codex findings are covered here:

- **P0-2** (role-level evidence, negative wins): exclusions anywhere on the role's own posting, or a
  location without India, are `contradicted`; the stored quote must be found on the role's own
  posting fetched now (a careers FAQ never counts); only `ELIGIBLE_CONFIRMED` can pass.
- **P0-3** (uncertain stays blocked): an `uncertain` attempt counts as possibly submitted in 4.5.
- **P0-4** (hash the exact bytes): each record keeps the SHA-256 of the raw ATS API response it used.
- **P1-4** (exact values): every identity, contact, link and policy answer must equal exactly what its
  stated source gives now; a phone matches on all digits, never a substring.
- **P1-5** (raw posting): the ATS must return exactly the packet's posting id on the packet's board,
  with the same title, open now.
- **P1-6** (clock rollback): the gate refuses when the clock is behind the newest recorded verification.

Deviation from section 2: the verifier is a package, not a `job_hunter/agents/` agent, so it can
be tested never to import the agents, the orchestrator or `policy` (`test_the_verifier_does_not_import_the_agents_it_checks`).
The Gmail sub-check of 4.5 is `live_only`: it holds live actions until the read-only inbox has been
read within 48 hours, and is recorded but not required in shadow mode.

