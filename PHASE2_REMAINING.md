# Phase 2 — remaining work

Status at the end of the Phase 2 session (2 Dec 2026, branch `claude-phase-2`). Items are ordered by value.

## Needs your action (credentials / decisions)

1. **Gmail OAuth** — not connected. Create the Google OAuth Web client and add it to `.env` (`docs/GMAIL_SETUP.md`). Until then outreach stays as local drafts.
2. **launchd recovery scheduler** — installed on 2 Dec 2026 (weekdays 08:30 IST; test run skipped correctly because a scan had just run). Remove with `scripts/launch_agent.py uninstall-scheduler`.
3. **Decide on automation** — submission, email sending, contact-form submission and follow-up sending are implemented but off. Turn any on only deliberately (`docs/SECURITY.md`); per-item approval stays required unless you also set `OUTBOUND_APPROVAL_REQUIRED=false`.
4. **Optional local model** — `LLM_PROVIDER=ollama`, `OLLAMA_MODEL=qwen3:8b` (installed; fits the 18 GB M3 Pro). Only used to choose among verified quotes.
5. **Re-import the n8n workflow** (optional) — the live workflow works unchanged because the API adds new sources; importing `n8n/workflows/daily-discovery.json` makes the definition match the repo (longer timeout, explicit new sources).

## Engineering follow-ups

1. **Employer URL coverage.** Extended on 2 Dec 2026: the lookup covers Greenhouse, Lever, Ashby, SmartRecruiters, Workable and Personio, checks boards already known for the company first, tries name variants, checks the employer name where the board reports one, and caches boards per scan. Live re-check of the 22 strong eligible matches without an employer link: 4 new packets awaiting approval; two others were found on the employer boards and are not open to India, so they dropped to manual review. The other 16 hire through their own platforms (Mercor, Toptal) or have no public ATS board; for those, paste the employer URL in the dashboard. Not covered: postings on the employer's own domain that are not on an ATS, Recruitee (token required), Lever EU boards in the name-guessing step.
2. **Company websites for aggregator jobs.** Only 18 companies have researched websites because aggregator listings rarely include an employer-named website link and domains are never guessed. Candidate sources: Greenhouse/Ashby board metadata, JSON-LD on official postings, and user-entered URLs.
3. **Live form-assistant validation.** The Playwright assistant is tested only on local pages. Try `--inspect-only` against a real Greenhouse/Lever/Ashby posting and tune label matching; multi-step wizards, iframes and custom widgets fall back to manual.
4. **Greenhouse application questions.** `fetch_greenhouse_questions` exists; wire it into packets so custom questions appear as unresolved items before you open the form.
5. **Sources not implemented.** Wellfound, Y Combinator Work at a Startup (login), JobPin, SeoulStart, Recruitee (token) — reasons in `job_hunter/sources/registry.py`. Add only via documented, permitted access.
6. **Speculative outreach** produced no drafts in the live run (needs an employer that publicly invites speculative applications *and* shows India/remote hiring *and* publishes a recruitment email). Expect few; review the rules after more research coverage.
7. **Google Sheets sync** — not implemented (optional in the brief). The Excel workbook is the reporting output.
8. **Agent log compaction.** New task rows store a CV hash and truncated text, but the 8,657 Phase 1 rows still hold full copies (~130 MB). A manual compaction script (with backup) was not written, to avoid deleting data without your decision.
9. **Hard-coded public profile facts** in `job_hunter/resume_import.py` (LinkedIn/GitHub URLs and headline, from Phase 1). Consider moving them to a private file; they remain in Git history either way.
10. **India state-level limits.** Remote-India roles limited to specific states are held at confidence 0.7 when your location is not listed. Confirm with employers whether NCR counts.
11. **Main branch.** `claude-phase-2` is not merged into `main`. The live containers run the Phase 2 code and the live database is on migration `20261202_03`; `alembic downgrade 20261202_02` restores the Phase 1 schema if you return to `main`.
