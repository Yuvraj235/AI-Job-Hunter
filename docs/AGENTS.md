# Runtime agents

Eleven executable agents live in `job_hunter/agents/`. Each implements `AgentService.execute(AgentTaskMessage) -> AgentOutcome`, has typed input/output contracts (`agents/contracts.py`, validated by the orchestrator), a retry budget (`max_attempts`), and is logged in `agent_tasks` with status, attempt, error, input (slimmed) and output. Deterministic agents run once; network agents retry with backoff. None of them can transmit anything to an employer.

These are runtime components. The files in `.claude/agents/` are separate **development-time** Claude Code subagents (safety review, source adapters, QA, research audit).

| Agent | Responsibility | Network | Success / failure statuses |
| --- | --- | --- | --- |
| `GlobalJobResearcher` | Fetch permitted sources + discovered ATS boards; AI/ML relevance filter; prioritise; round-robin to 100; per-source health | yes (2 attempts) | completed / failed when every source failed |
| `StartupHunterAgent` | Size/stage only from explicit metadata | no | completed |
| `CompanyWebsiteIntelligenceAgent` | Official site research (robots-aware, SSRF-safe, same-site redirects, ≤6 pages): about, products, AI/ML capabilities, tech mentioned, careers page, open positions (JSON-LD), ATS links, HQ, remote policy, India hiring evidence, ranked recruitment contacts, contact forms, speculative signals, structured people; `unknown` for anything unverified | yes (2 attempts, 45 s budget) | completed / needs_research (no URL, robots, errors) |
| `IndiaEligibilityAgent` | ELIGIBLE_CONFIRMED / ELIGIBLE_CONTRACTOR / ELIGIBLE_EOR / INELIGIBLE / UNKNOWN_REQUIRES_REVIEW with quote, URL, confidence, date, arrangement, countries, contractor/EOR, authorisation | no | completed / needs_research (unknown) |
| `CVMatchingAgent` | Scoring v2: role 20, skills 35 (required vs preferred), experience & seniority 20, domain 10, education 5, arrangement 5, startup 5; missing requirements; disqualifiers cap at 60 (non-target roles at 30) | no | completed |
| `QualityAssuranceAgent` | Completeness, URL integrity, attribution, English-only, non-English language requirements | no | completed / needs_research (manual review) |
| `ResumeTailoringAgent` | Truth-preserving tailored CV (MD/DOCX/PDF); every line traced to the CV. Runs during every scan for each strong match (AI/ML target role, score ≥ `MIN_APPLICATION_SCORE`, eligibility not `INELIGIBLE`; once per job and content hash) and again at packet preparation, which reuses that version. Strong-match CVs are also copied to `TAILORED_CV_EXPORT_DIR` | no (writes private files and the owner's visible copy) | completed / needs_research (truth check failed; nothing written) |
| `ApplicationAgent` | Gates + packet: official channel, ATS detection, cover letter (claim-checked), truthful answers, unresolved questions. Never submits | no | completed / needs_research (blocked, daily limit) |
| `RecruiterOutreachAgent` | Contact hierarchy; company-specific draft quoting the employer's own site; speculative mode only when invited; never guesses addresses; optional LLM picks among verified quotes | optional LLM | completed / needs_research (no contact, no verified research, claim check failed) |
| `FollowUpAgent` | One polite follow-up draft (configurable) after confirmed submission/send; never after reply, rejection, closure or outcome | no | completed |
| `ReportingAgent` | Scan summary for the audit log | no | completed |

## Gates before a packet is prepared

All must pass (`policy.evaluate_application_gates`): confirmed India eligibility with confidence ≥ `MIN_ELIGIBILITY_CONFIDENCE` (0.8), QA pass, score ≥ `MIN_APPLICATION_SCORE` (70), AI/ML target role, no disqualifiers, a verified application URL that is not LinkedIn/Indeed, official vacancy not closed, emergency stop off, and daily capacity remaining. A high score never overrides an eligibility failure — eligibility is not part of the score at all.

## Contact hierarchy

1. Official recruitment email (careers@, jobs@, talent@… on an official page) or a contact stated in the job posting
2. Official careers contact (an address on the careers page in an apply/CV context)
3. Public talent-acquisition contact (structured data on the official site)
4. Public recruiter
5. Founder / CTO with a published address
6. Appropriate official contact form (recruitment purpose, or a general form that explicitly invites job enquiries)
7. Otherwise saved for later — nothing is drafted
