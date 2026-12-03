# Employer application workflow

## What happens automatically (local only)

For each discovered AI/ML role the pipeline researches the employer, verifies India eligibility, scores the fit and, **only if every gate passes**, prepares a packet:

1. **Official channel.** If the listing came from an aggregator, the system looks for the same vacancy on the employer's own public ATS board (Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Personio). Boards already linked to the company (from its website or an earlier match) are checked first, then boards named after the company (e.g. `johnsnow`, `johnsnowlabs`). A posting is accepted only on the same title; a title that differs only by arrangement words or pay ("- Fully Remote | $85/hr") is accepted only when exactly one posting on the board fits; places are never ignored. Where the board reports an employer name (SmartRecruiters, Workable, Personio) it must match the company. Misses are rechecked after 3 days (`OFFICIAL_LOOKUP_RETRY_DAYS`); unreachable boards are retried on the next scan; at most `OFFICIAL_LOOKUP_BUDGET` lookups run per scan. The employer's own location and text then replace the aggregator's and eligibility is re-judged. (Live result on 2 Dec 2026: of 5 aggregator listings matched this way, only 1 was really open to India.)
2. **Tailored CV** (`tailored_cvs/job_<id>/…pdf|docx|md` in the private volume): skills, bullets and projects reordered for the role; nothing added or removed; a truth check proves every line comes from your CV. The original CV is never changed.
3. **Cover letter** quoting one verified sentence from the employer's own posting or site (with its URL) plus one or two verbatim CV highlights. Your role title, location and degree come only from the CV (a location the import could not read from the CV is written as "India", your stated base).
4. **Answers**: name, email, phone, location, links, "willing to relocate: No", "remote from India". A value is labelled "from the CV" only when the import read it from the CV text; anything else (e.g. a configured link) is left for you to confirm. Visa, salary, notice period, start date and years of experience are left blank on purpose — answer them yourself.
5. **Truth check.** Every candidate statement in the letter and every pre-filled answer must trace to the CV or to your stated policy (based in India, remote only, no relocation). Any unsupported claim blocks the packet (`blocked_truth_check`); nothing is stored.
6. Status `AWAITING_APPROVAL`. Nothing has been sent.

## Gates before any packet (P0 hardening, Dec 2026)

A packet is prepared only when **all** of these pass. The match score is never consulted by them, so a score of 100 cannot override a failure. A failed check marks the job `rejected`; an unknown or ambiguous one marks it `needs_review` (the reasons are on the job and in `metadata.application_gates`).

| Check | Pass | Review | Reject |
|---|---|---|---|
| Remote | Listed as remote | Arrangement unstated, or "remote" contradicted by office wording | Hybrid or on-site |
| India | Explicit evidence with quote, URL, page type, timestamp, confidence ≥ 0.8 | Unknown, conflicting or low confidence | Excluded (e.g. "worldwide except India", "not hiring in India", US-only, another country's work authorisation) |
| Engagement | Employee, contractor or EOR stated in the posting or job type | Not stated | — |
| Seniority | Junior / entry-level / graduate / associate | Intern, or no level signal at all | Mid, senior, lead, staff, principal, director, levelled titles ("Engineer II", "L5") and mixed titles ("Junior/Senior") |
| Experience | At most 1 year required ("0-1", "up to 1", "1+") | Ambiguous ("several years") or none stated for an unlevelled title | More than 1 year ("1-2", "2+", "minimum 2"); the strictest mention wins |
| English | Labelled English or clear English text | Not enough text to tell | Another language required |
| Vacancy | Employer-origin posting (own ATS or own domain), explicitly OPEN, verified within 72 h (`VACANCY_VERIFICATION_MAX_AGE_HOURS`), application link also employer-origin | Unknown, unreachable, stale, or an aggregator link | Closed |

Negative India wording beats generic worldwide wording unless the employer's own current posting for this role names India. A company having employees or an office in India never counts. Careers evidence is trusted only from pages whose own URL or title is a careers or job page; a homepage, About or Products page is never relabelled as careers.

An aggregator application link never stands in for the employer's posting: the company-first lookup runs even when a job board supplies a link. If the employer page is not on a supported ATS, open it yourself, check it is open, and record it with **Employer's application URL** and `confirmed_open: true`; that counts as an explicit OPEN check for 72 hours.

Packets are capped at `APPLICATIONS_PER_DAY` (20; max 100). If a later check fails (posting closed, eligibility changed), the packet is withdrawn automatically with the reason. Packets you dismiss are never revived.

## What you do

1. Dashboard → **Applications & outreach** → open the packet. Read the cover letter, answers, evidence and the tailored CV (download PDF/DOCX/MD).
2. Either:
   * **Apply yourself**: open the employer page, apply, then record **Record an outcome → SUBMITTED** on the job (prevents duplicates and starts follow-up tracking); or
   * **Use the form assistant** on your Mac (visible browser):
     ```bash
     .venv/bin/python scripts/form_assist.py --application-id <ID> --cv data/private/tailored_cvs/<file>.pdf
     ```
     It opens the official page and pre-fills verified text fields. It does not select or upload a CV until the exact submission approval passes; the CV bytes must match the packet's tailored attachment. It takes a screenshot to `data/private/evidence/forms/` and stops at CAPTCHAs, logins or unanswered required questions so you can finish by hand. It never ticks consent boxes or substitutes the original CV. See `docs/CONTACT_FORM_AUTOMATION.md`.
3. If a strong, eligible job has no verified employer page, open the source listing, follow it to the employer's own application page and paste that URL into **Employer's application URL** on the job. Job boards, LinkedIn and Indeed are refused.

## Automated submission (implemented, disabled)

`scripts/form_assist.py --application-id <ID> --submit` clicks submit only if the API's permission guard allows it: `DRY_RUN=false`, `AUTO_SUBMIT_ENABLED=true`, emergency stop off, daily cap not reached, and your approval of that exact packet (**Approve this exact content**). The result becomes `SUBMITTED` only when the employer page shows a confirmation; otherwise it is `submit_unconfirmed` and you check manually. LinkedIn/Indeed automation, CAPTCHA/MFA bypass and unrelated forms are never used.

## Outreach emails

Drafted only for eligible vacancies that do not fail a hard gate above (or employers that publicly invite speculative applications) when a recruitment contact is **published** — by the hierarchy: recruitment email → careers contact → talent acquisition → recruiter → founder/CTO → recruitment form. Addresses are never guessed. Each email quotes the company's own words and your CV; see `docs/GMAIL_SETUP.md` for drafts and sending.

## Outcomes and follow-ups

Record INTERVIEW / OFFER / REJECTED / CLOSED on the job. After a confirmed submission or sent email, one follow-up draft is scheduled after 7 business days (`FOLLOW_UP_AFTER_DAYS`, `MAX_FOLLOW_UPS`). No follow-up is prepared after a reply, rejection, closure or recorded outcome.
