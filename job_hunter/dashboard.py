from __future__ import annotations

import os
import re

import httpx
import pandas as pd
import streamlit as st

API_BASE = os.getenv("JOB_HUNTER_API_URL", "http://127.0.0.1:8000").rstrip("/")
BROWSER_API_BASE = os.getenv("JOB_HUNTER_BROWSER_API_URL", "http://localhost:8000").rstrip("/")
TIMEOUT = 30.0
SCAN_TIMEOUT = 1800.0
SOURCES = [
    "startupjobs",
    "hackernews",
    "jobicy",
    "remotive",
    "adzuna",
    "arbeitnow",
    "himalayas",
    "remoteok",
    "weworkremotely",
    "workingnomads",
    "greenhouse",
    "lever",
    "ashby",
    "smartrecruiters",
    "workable",
    "personio",
]
ELIGIBILITY = [
    "All",
    "ELIGIBLE_ANY",
    "ELIGIBLE_CONFIRMED",
    "ELIGIBLE_CONTRACTOR",
    "ELIGIBLE_EOR",
    "UNKNOWN_REQUIRES_REVIEW",
    "INELIGIBLE",
]
PIPELINE = [
    "All",
    "DISCOVERED",
    "COMPANY_VERIFIED",
    "ELIGIBILITY_PENDING",
    "ELIGIBLE",
    "MATCHED",
    "PREPARATION_PENDING",
    "CV_TAILORED",
    "DRAFT_READY",
    "AWAITING_APPROVAL",
    "SUBMITTED",
    "FAILED",
    "REJECTED",
    "INTERVIEW",
    "OFFER",
    "CLOSED",
]


class LoginRequired(Exception):
    """The API session is missing, expired or revoked."""


def _headers() -> dict[str, str]:
    """The owner session token lives only in this Streamlit session's server-side memory: never in
    a cookie, the URL, the browser or a file."""
    token = st.session_state.get("api_token")
    return {"Authorization": f"Bearer {token}"} if token else {}


def _checked(response: httpx.Response) -> httpx.Response:
    if response.status_code == 401:
        st.session_state.pop("api_token", None)
        raise LoginRequired()
    response.raise_for_status()
    return response


def get(path: str, params: dict | None = None):
    return _checked(httpx.get(f"{API_BASE}{path}", params=params, headers=_headers(), timeout=TIMEOUT)).json()


def get_bytes(path: str, params: dict | None = None) -> bytes:
    return _checked(httpx.get(f"{API_BASE}{path}", params=params, headers=_headers(), timeout=TIMEOUT)).content


def post(path: str, body: dict | None = None, params: dict | None = None, timeout: float = TIMEOUT):
    return _checked(
        httpx.post(f"{API_BASE}{path}", json=body, params=params, headers=_headers(), timeout=timeout)
    ).json()


def upload_resume(uploaded_file) -> dict:
    response = httpx.post(
        f"{API_BASE}/api/v1/profile/import",
        files={
            "file": (
                uploaded_file.name,
                uploaded_file.getvalue(),
                uploaded_file.type or "application/octet-stream",
            )
        },
        headers=_headers(),
        timeout=TIMEOUT,
    )
    return _checked(response).json()


def offer_download(label: str, path: str, file_name: str, key: str, params: dict | None = None) -> None:
    """Authenticated download: fetched server-side with the session token, then handed to the
    browser as data (a plain link would carry no credential)."""
    if st.button(label, key=f"fetch_{key}", use_container_width=True):
        try:
            st.session_state[f"download_{key}"] = get_bytes(path, params)
        except LoginRequired:
            raise
        except Exception as exc:  # noqa: BLE001
            st.error(f"Download failed: {error_detail(exc)}")
    data = st.session_state.get(f"download_{key}")
    if data is not None:
        st.download_button(f"Save {file_name}", data=data, file_name=file_name, key=f"save_{key}",
                           use_container_width=True)


def login_form() -> None:
    st.info("Sign in with the owner password (set it on the host with `python -m job_hunter.auth set-password`).")
    with st.form("login"):
        password = st.text_input("Owner password", type="password")
        submitted = st.form_submit_button("Sign in")
    if submitted and password:
        try:
            response = httpx.post(f"{API_BASE}/api/v1/auth/login", json={"password": password}, timeout=TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            st.error(f"The local API is unavailable at {API_BASE}. ({type(exc).__name__})")
            st.stop()
        if response.status_code == 200:
            st.session_state["api_token"] = response.json()["token"]
            st.rerun()
        st.error(error_detail(httpx.HTTPStatusError("login", request=response.request, response=response)))
    st.stop()


def error_detail(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            return str(exc.response.json().get("detail"))
        except Exception:  # noqa: BLE001
            return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


st.set_page_config(page_title="YUVRAJ AI JOB HUNTER", page_icon="🧭", layout="wide")
st.title("YUVRAJ AI JOB HUNTER")
st.caption(
    "Company-first, India-eligible AI/ML job research and application preparation. "
    "LinkedIn/Indeed are excluded. Every external action needs its own switch and your approval."
)

if not st.session_state.get("api_token"):
    login_form()

try:
    health = get("/api/v1/system/status")
    stats = get("/api/v1/stats")
    safety = get("/api/v1/safety")
except LoginRequired:
    st.warning("Your session expired or was revoked; sign in again.")
    login_form()
except Exception as exc:  # noqa: BLE001
    st.error(f"The local API is unavailable at {API_BASE}. Start the API service first. ({type(exc).__name__})")
    st.stop()

try:
    gmail_status = get("/api/v1/gmail/status")
except Exception:  # noqa: BLE001
    gmail_status = {"configured": False, "connected": False, "capability": "create_drafts_only"}

# ------------------------------------------------------------------ warnings
scheduler = stats.get("scheduler", {})
if scheduler.get("overdue"):
    st.warning(
        f"The weekday 08:00 IST discovery run looks overdue (last run: {scheduler.get('last_scan_at') or 'never'}). "
        "Check that the Mac was awake and OrbStack/n8n are running."
    )
failed = stats.get("failed_workflows", {})
if failed.get("scan_failures_today") or failed.get("failed_agent_tasks_24h"):
    st.warning(
        f"Failures: {failed.get('scan_failures_today', 0)} scan(s) today, "
        f"{failed.get('failed_agent_tasks_24h', 0)} agent task(s) in the last 24 h. See Agents and Sources tabs."
    )
broken_sources = [row["source"] for row in stats.get("source_health_history", []) if row.get("reliability", 1) < 0.5]
if broken_sources:
    st.warning("Unreliable sources (<50% success recently): " + ", ".join(broken_sources))

with st.sidebar:
    if st.button("Sign out", key="sign_out"):
        try:
            post("/api/v1/auth/logout")
        except Exception:  # noqa: BLE001 - the local token is discarded either way
            pass
        for key in [key for key in st.session_state if key == "api_token" or str(key).startswith("download_")]:
            st.session_state.pop(key, None)
        st.rerun()
    st.header("Controls")
    stop = st.toggle(
        "Emergency stop",
        value=safety["emergency_stop"],
        help="Blocks scans, preparation and every external action. Data is not deleted.",
    )
    if stop != safety["emergency_stop"]:
        post("/api/v1/safety/emergency-stop", params={"enabled": str(stop).lower()})
        st.rerun()
    st.markdown(
        "\n".join(
            [
                f"- Dry run: **{safety['dry_run']}**",
                f"- Automatic submission: **{'enabled' if safety['auto_submit_enabled'] else 'off'}**",
                f"- Owner-assisted submission: **{'enabled' if safety.get('assisted_submit_enabled') else 'off'}**",
                f"- Email sending: **{'enabled' if safety['email_send_enabled'] else 'off'}**",
                f"- Contact-form submission: **{'enabled' if safety['contact_form_submit_enabled'] else 'off'}**",
                f"- Follow-up sending: **{'enabled' if safety['follow_up_send_enabled'] else 'off'}**",
                f"- Relocation: **{'enabled' if safety.get('relocation_enabled') else 'off'}**",
                f"- English only: **{safety.get('english_only', True)}**",
                f"- Per-item approval required: **{safety.get('outbound_approval_required', True)}**",
            ]
        )
    )
    st.caption(
        f"Preparation needs confirmed India eligibility (confidence ≥ {health.get('min_eligibility_confidence', 0.8)}), "
        f"a QA pass and a score ≥ {health['min_application_score']}/100."
    )
    st.divider()
    st.subheader("Discovery")
    sources = st.multiselect("Sources", SOURCES, default=SOURCES)
    scan_limit = st.slider("Per-source cap", min_value=10, max_value=100, value=100, step=10)
    if st.button("Run discovery now", type="primary", disabled=stop or not sources, use_container_width=True):
        with st.spinner("Fetching sources, researching companies and applying gates…"):
            try:
                result = post(
                    "/api/v1/scan",
                    {"sources": sources, "limit_per_source": scan_limit, "include_default_sources": False},
                    timeout=SCAN_TIMEOUT,
                )
                st.success(
                    f"Scan complete: {result['discovered']} listings, {result['eligible']} India-eligible, "
                    f"{result['needs_review']} need review."
                )
                if result.get("source_errors"):
                    st.warning(result["source_errors"])
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(f"Discovery failed: {error_detail(exc)}")
    if st.button("Re-evaluate stored jobs (no network)", disabled=stop, use_container_width=True):
        try:
            st.success(post("/api/v1/jobs/reevaluate", timeout=SCAN_TIMEOUT))
            st.rerun()
        except Exception as exc:  # noqa: BLE001
            st.error(f"Re-evaluation failed: {error_detail(exc)}")
    offer_download("Download Excel workbook", "/api/v1/workbook", "Yuvraj_AI_Job_Hunter.xlsx", "workbook")
    st.caption(
        f"Schedule: {scheduler.get('schedule', '')}. Last run: {scheduler.get('last_scan_at') or 'never'}. "
        f"Next: {scheduler.get('next_run', '')}."
    )

if health["profile_imported"]:
    try:
        profile = get("/api/v1/profile")
        st.caption(f"Candidate profile: {profile['full_name']} · {profile['location']} · resume imported")
    except Exception:  # noqa: BLE001
        pass
else:
    st.warning("Import the authoritative resume before matching jobs. No candidate claims will be guessed.")
    resume_file = st.file_uploader("Resume file (PDF, DOCX, TXT, or Markdown)", type=["pdf", "docx", "txt", "md"])
    if resume_file and st.button("Import resume privately", type="primary"):
        try:
            imported = upload_resume(resume_file)
            st.success(f"Imported {imported['full_name']} into local private storage.")
            st.rerun()
        except Exception as exc:  # noqa: BLE001
            st.error(f"Resume import failed: {error_detail(exc)}")

quota = stats.get("daily_quota", {})
metric_rows = [
    ("Total jobs", stats.get("jobs_discovered", 0)),
    ("Discovered today", stats.get("jobs_discovered_today", 0)),
    ("Companies researched", stats.get("companies_investigated", 0)),
    ("Startups", stats.get("startups_discovered", 0)),
    ("India eligible", stats.get("eligible_confirmed", 0)),
    ("Contractor eligible", stats.get("eligible_contractor", 0)),
    ("EOR eligible", stats.get("eligible_eor", 0)),
    ("Ineligible", stats.get("ineligible", 0)),
    ("Unknown eligibility", stats.get("unknown_eligibility", 0)),
    ("Avg score (AI/ML roles)", stats.get("average_relevant_match_score", 0)),
    ("Strong matches (≥75)", stats.get("strong_matches", 0)),
    ("CVs tailored", stats.get("cvs_tailored", 0)),
    ("Applications prepared", stats.get("applications_prepared", 0)),
    ("Awaiting approval", stats.get("applications_awaiting_approval", 0)),
    ("Applications submitted", stats.get("applications_submitted", 0)),
    ("Emails drafted", stats.get("emails_drafted", 0)),
    ("Emails sent", stats.get("emails_sent", 0)),
    ("Replies", stats.get("replies_received", 0)),
    ("Interviews", stats.get("interviews", 0)),
    ("Offers", stats.get("offers", 0)),
    ("Follow-ups due", stats.get("follow_up_queue", 0)),
    ("Recruitment contacts", stats.get("direct_hr_emails", 0) + stats.get("job_posting_contacts", 0)),
    ("Employer ATS boards", stats.get("ats_boards_known", 0)),
    ("Daily quota", f"{quota.get('prepared_today', 0)}/{quota.get('limit', 0)}"),
]
for start in range(0, len(metric_rows), 8):
    columns = st.columns(8)
    for column, (label, value) in zip(columns, metric_rows[start : start + 8], strict=False):
        column.metric(label, value)

tabs = st.tabs(
    ["Decision queue", "Packet view", "Funnel", "Jobs", "Applications & outreach", "Company research",
     "Contacts & forms", "Source health", "Agent health", "Follow-ups"]
)
(tab_decisions, tab_packet_view, tab_funnel, tab_jobs, tab_applications, tab_companies, tab_contacts, tab_sources,
 tab_agents, tab_followups) = tabs


def act(label: str, key: str, path: str, body: dict | None = None, *, success: str = "",
        timeout: float = TIMEOUT, disabled: bool = False, button_type: str = "secondary") -> dict | None:
    """One owner action button: POST to the authenticated API, show the outcome, refresh."""
    if not st.button(label, key=key, disabled=disabled, type=button_type, use_container_width=True):
        return None
    try:
        result = post(path, body, timeout=timeout)
    except LoginRequired:
        raise
    except Exception as exc:  # noqa: BLE001
        st.error(error_detail(exc))
        return None
    st.session_state["decision_flash"] = success or "Done."
    st.rerun()
    return result


def render_identity(item: dict, index: int) -> None:
    jobs_text = ", ".join(f"#{job['job_id']} {job['title']} ({job['score']})" for job in item["jobs"][:5])
    with st.expander(f"{item['company']} — {len(item['jobs'])} strong job(s): {jobs_text}"):
        st.caption(item.get("note", ""))
        for reason in item.get("reasons", []):
            st.warning(reason)
        if item.get("other_blockers"):
            st.caption("Other open checks: " + "; ".join(item["other_blockers"]))
        for stale in item.get("stale_packets", []):
            st.error(f"Packet #{stale['application_id']} ({stale['status']}) can no longer be approved or submitted: "
                     "its employer identity does not hold now. Re-confirm the identity or dismiss the packet.")
        st.markdown("**Claimed by the job sources (not proof):** " + (", ".join(item["claimed_domains"]) or "—"))
        for url in item.get("candidate_urls", [])[:6]:
            st.link_button(f"Open {url[:80]}", url)
        url = st.text_input("Employer domain or ATS board URL to confirm", key=f"identity_url_{index}",
                            value=(item.get("candidate_urls") or [""])[0])
        confirmed = st.checkbox(f"I checked this myself: it belongs to {item['company']}", key=f"identity_ok_{index}")
        if st.button("Confirm identity and re-check these jobs", key=f"identity_confirm_{index}",
                     disabled=not (confirmed and url), type="primary", use_container_width=True):
            try:
                post("/api/v1/employers/identity/confirm",
                     {"company": item["company"], "url": url, "confirmed": True, "note": "Confirmed in the decision queue."})
                outcomes = [post(f"/api/v1/jobs/{job['job_id']}/recheck", timeout=SCAN_TIMEOUT) for job in item["jobs"]]
                ready = sum(1 for row in outcomes if any(a.get("channel") == "official_application_url"
                                                         for a in row.get("applications", [])))
                st.session_state["decision_flash"] = (
                    f"Identity confirmed for {item['company']}; re-checked {len(outcomes)} job(s), {ready} with a packet.")
                st.rerun()
            except LoginRequired:
                raise
            except Exception as exc:  # noqa: BLE001
                st.error(error_detail(exc))
        st.dataframe(pd.DataFrame(item["jobs"]), use_container_width=True, hide_index=True)


def render_revocable(employer: dict, index: int) -> None:
    identity = employer.get("identity") or {}
    links = [("domain", row["domain"]) for row in identity.get("domains", [])] + [
        ("ats_board", f"{row['provider']}:{row['slug']}") for row in identity.get("boards", [])]
    with st.expander(f"{employer['company']} — verified ({len(links)} link(s)); {len(employer['packets'])} open packet(s)"):
        st.json({"domains": identity.get("domains", []), "boards": identity.get("boards", [])})
        reason = st.text_input("Reason for revoking", key=f"revoke_reason_{index}")
        for position, (kind, value) in enumerate(links):
            act(f"Revoke {kind} {value}", f"revoke_{index}_{position}", "/api/v1/employers/identity/revoke",
                {"company": employer["company"], "kind": kind, "value": value, "reason": reason or "Revoked by the owner."},
                success=f"Revoked {value}; dependent packets were withdrawn.", disabled=not reason)


def render_eligibility(item: dict) -> None:
    job_id = item["job_id"]
    with st.expander(f"#{job_id} {item['title']} — {item['company']} · score {item['score']} · "
                     f"{item['eligibility_status']} ({item['eligibility_confidence']:.2f})"):
        st.caption(item.get("note", ""))
        st.write(item.get("eligibility_reason") or "")
        if item.get("india_check"):
            st.caption(f"India check: {item['india_check'].get('decision')} — {item['india_check'].get('reason')}")
        for reason in item.get("reasons", [])[:8]:
            st.caption(f"• {reason}")
        with st.popover("Evidence"):
            st.json(item.get("eligibility_evidence") or [])
        if item.get("application_url"):
            st.link_button("Open employer posting", item["application_url"])
        elif item.get("source_url"):
            st.link_button("Open source listing", item["source_url"])
        cols = st.columns(3)
        with cols[0]:
            act("Re-check on the employer posting", f"elig_recheck_{job_id}", f"/api/v1/jobs/{job_id}/recheck",
                success="Re-checked.", timeout=SCAN_TIMEOUT)
        with cols[1]:
            act("Snooze 7 days", f"elig_snooze_{job_id}", f"/api/v1/jobs/{job_id}/decision",
                {"decision": "snooze", "days": 7}, success="Snoozed.")
        with cols[2]:
            act("Dismiss", f"elig_dismiss_{job_id}", f"/api/v1/jobs/{job_id}/decision",
                {"decision": "dismiss"}, success="Dismissed.")


def render_packet(item: dict, section: str) -> None:
    application_id = item["application_id"]
    action = "application_submit" if item["channel"] == "official_application_url" else "email_send"
    with st.expander(f"#{application_id} {item['company']} · {item['title']} · {item['channel']} · {item['status']}"):
        packet_detail = get(f"/api/v1/applications/{application_id}")
        if packet_detail.get("application_url"):
            st.link_button("Open employer application page", packet_detail["application_url"])
        if item["channel"] == "official_application_url":
            st.text_area("Cover letter", value=packet_detail.get("cover_letter", ""), height=180, disabled=True,
                         key=f"{section}_cover_{application_id}")
        else:
            st.text_input("To", value=packet_detail.get("recipient", ""), disabled=True, key=f"{section}_to_{application_id}")
            st.text_area("Email", value=packet_detail.get("body", ""), height=180, disabled=True,
                         key=f"{section}_body_{application_id}")
        form = packet_detail.get("ats_form") or {}
        if form.get("questions"):
            st.markdown(f"**Employer questions** ({form.get('provider')}, fetch: {form.get('fetch_status')})")
            st.dataframe(pd.DataFrame([{k: q.get(k) for k in ("label", "required", "status", "value", "source", "note")}
                                       for q in form["questions"]]), use_container_width=True, hide_index=True)
        if packet_detail.get("tailored_cv"):
            offer_download("Download tailored CV (PDF)", f"/api/v1/applications/{application_id}/cv",
                           f"tailored_cv_{application_id}.pdf", f"{section}_cv_{application_id}", {"format": "pdf"})
        permission = packet_detail.get("permission", {})
        st.caption(f"{action}: {'ALLOWED' if permission.get('allowed') else 'blocked'} — "
                   + "; ".join(permission.get("reasons", [])))
        identity_problems = item.get("identity_problems") or packet_detail.get("identity_problems") or []
        for problem in identity_problems:
            st.error(problem)
        cols = st.columns(3)
        with cols[0]:
            act("Approve this exact content", f"{section}_approve_{application_id}",
                f"/api/v1/applications/{application_id}/approve", {"action": action},
                success="Approved (nothing was sent or submitted).", button_type="primary",
                disabled=bool(item.get("blocking_questions") or identity_problems))
        with cols[1]:
            act("Revoke approval", f"{section}_revoke_{application_id}", f"/api/v1/applications/{application_id}/approve",
                {"action": action, "decision": "revoked"}, success="Approval revoked.")
        with cols[2]:
            act("Dismiss", f"{section}_dismiss_{application_id}", f"/api/v1/applications/{application_id}/review",
                {"decision": "dismissed"}, success="Dismissed.")
        if item.get("blocking_questions"):
            st.caption("Answer the required employer questions (Missing answers) before approving.")
        if identity_problems:
            st.caption("The employer's identity must be verified again (Employer identity) before approving.")


def render_answers(item: dict) -> None:
    application_id = item["application_id"]
    packet_detail = get(f"/api/v1/applications/{application_id}")
    questions = {q["field"]: q for q in (packet_detail.get("ats_form") or {}).get("questions", [])}
    with st.expander(f"#{application_id} {item['company']} · {item['title']} — {len(item['blocking_questions'])} "
                     "required question(s) unanswered"):
        st.caption("Only your own, true answers. They become part of the approved packet; changing them after "
                   "approval needs a fresh approval.")
        with st.form(f"answers_{application_id}"):
            values: dict[str, str] = {}
            remember: list[str] = []
            for blocked in item["blocking_questions"]:
                question = questions.get(blocked["field"], blocked)
                label = f"{question.get('label')} ({blocked['status']})"
                if question.get("note"):
                    st.caption(question["note"])
                if question.get("options"):
                    choice = st.selectbox(label, ["—", *question["options"]], key=f"ans_{application_id}_{blocked['field']}")
                    values[blocked["field"]] = "" if choice == "—" else choice
                else:
                    values[blocked["field"]] = st.text_input(label, value=question.get("value") or "",
                                                             key=f"ans_{application_id}_{blocked['field']}")
                if st.checkbox("Save for later applications", key=f"rem_{application_id}_{blocked['field']}"):
                    remember.append(blocked["field"])
            if st.form_submit_button("Save answers"):
                answers = {field: value for field, value in values.items() if value}
                try:
                    result = post(f"/api/v1/applications/{application_id}/answers",
                                  {"answers": answers, "remember": [field for field in remember if field in answers]})
                    st.session_state["decision_flash"] = (
                        f"Saved. {len(result['ats_form'].get('blocking', []))} required question(s) still open.")
                    st.rerun()
                except LoginRequired:
                    raise
                except Exception as exc:  # noqa: BLE001
                    st.error(error_detail(exc))
        owner_on_form = (packet_detail.get("ats_form") or {}).get("owner_on_form") or []
        if owner_on_form:
            st.caption("You answer these yourself on the employer's form: "
                       + ", ".join(entry["label"] for entry in owner_on_form))


def render_attempt(item: dict) -> None:
    application_id = item.get("application_id")
    if item["kind"] == "manual_completion":
        with st.expander(f"#{application_id} {item['company']} · {item['title']} — {item['status']}"):
            st.write(item.get("next_action") or "")
            if item.get("application_url"):
                st.link_button("Open employer application page", item["application_url"])
            st.json(item.get("form_runs") or [])
        return
    attempt = item["attempt"]
    with st.expander(f"#{application_id} {item.get('company', '')} · {item.get('title', '')} — attempt "
                     f"{attempt['attempt']} {attempt['state'].upper()}", expanded=True):
        st.warning(item.get("note", ""))
        st.write(f"Handed to you at {attempt['handed_off_at'] or '—'}; observed: {attempt['outcome'] or 'nothing yet'}.")
        evidence = attempt.get("evidence") or {}
        if evidence.get("confirmation_evidence"):
            st.success(f"Confirmation seen: {evidence['confirmation_evidence'][:300]}")
        if evidence.get("final_url"):
            st.caption(f"Last page: {evidence['final_url']}")
        with st.popover("Attempt evidence"):
            st.json({"evidence": evidence, "vacancy": attempt.get("vacancy_evidence"), "events": attempt.get("events")})
        note = st.text_input("Note (what you checked)", key=f"attempt_note_{application_id}")
        cols = st.columns(2)
        with cols[0]:
            act("I submitted it", f"attempt_submitted_{application_id}",
                f"/api/v1/applications/{application_id}/attempts/resolve",
                {"outcome": "submitted", "note": note}, success="Recorded as submitted by you.", button_type="primary")
        with cols[1]:
            act("I did not submit it", f"attempt_not_{application_id}",
                f"/api/v1/applications/{application_id}/attempts/resolve",
                {"outcome": "not_submitted", "note": note},
                success="Recorded as not submitted; approve again before another attempt.")


# ------------------------------------------------------------------ packet view and agent health
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~$])")
STATE_ICON = {"done": "✅", "blocked": "⛔", "waiting": "⚪"}
CHECK_ICON = {"established": "✅", "contradicted": "⛔", "not_established": "⚪"}
CHECK_LABELS = {
    "official_vacancy": "Official vacancy", "india_eligibility": "India eligibility", "vacancy_status": "Still open",
    "destination": "Employer's own ATS", "duplicates": "No duplicate", "gmail_history": "Gmail history",
    "candidate_facts": "Your facts",
}
CRITERIA_LABELS = {
    "evaluated_at_least_50": "At least 50 opportunities evaluated",
    "zero_india_false_positives": "No wrong India-eligibility decisions",
    "zero_unsupported_claims": "No unsupported claims",
    "zero_duplicate_attempts": "No duplicate attempts",
    "every_proposal_reviewed": "Every proposal reviewed by you",
    "drills_passed": "Crash-recovery and emergency-stop drills passed",
}
BREAKER_LABELS = {
    "failed_attempts_in_a_row": "Two failed submissions in a row",
    "confirmation_mismatch": "A confirmation email matches no application",
    "verifier_hold_spike": "The verifier holds most live checks",
    "no_jobs_found": "Two scans in a row found no jobs",
}
AGENT_ICON = {"ok": "🟢", "degraded": "🟡", "failing": "🔴", "idle": "⚪"}


def plain(text: object) -> str:
    """Untrusted text (postings, company sites, emails) shown literally in Streamlit markdown:
    no links, images, HTML or formulas can come from it."""
    return _MARKDOWN_SPECIAL.sub(r"\\\1", str(text or ""))


def plain_paragraphs(text: str) -> None:
    for paragraph in re.split(r"\n\s*\n", text or ""):
        if paragraph.strip():
            st.markdown(plain(paragraph.strip()).replace("\n", "  \n"))


def initials(company: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", company or "")
    return ("".join(word[0] for word in words[:2]) or "?").upper()


def owner_action(label: str, key: str, path: str, body: dict | None = None, *, success: str,
                 timeout: float = TIMEOUT) -> None:
    """A button in the packet view: POST once on click, then show the outcome at the top of the tab."""
    if not st.button(label, key=key, use_container_width=True):
        return
    try:
        post(path, body, timeout=timeout)
    except LoginRequired:
        raise
    except Exception as exc:  # noqa: BLE001
        st.error(error_detail(exc))
        return
    st.session_state["packet_flash"] = success
    st.rerun()


def render_outcome_bars(numbers: dict) -> None:
    rows = [("Tailored applications", numbers.get("cvs_tailored", 0)),
            ("Submitted or sent", numbers.get("applications_submitted", 0) + numbers.get("emails_sent", 0)),
            ("Interviews", numbers.get("interviews", 0)), ("Offers", numbers.get("offers", 0))]
    top = max([value for _label, value in rows] + [1])
    with st.container(border=True):
        st.caption("job-search / results")
        for label, value in rows:
            st.progress(min(value / top, 1.0), text=f"**{value}** {label}")


def render_packet_cards(packets: list[dict]) -> None:
    ranked = sorted(packets, key=lambda row: (-(row.get("score") or 0), -row["id"]))[:12]
    if st.session_state.get("view_packet") not in {row["id"] for row in packets} and ranked:
        st.session_state["view_packet"] = ranked[0]["id"]
    for start in range(0, len(ranked), 3):
        for column, row in zip(st.columns(3), ranked[start:start + 3], strict=False):
            with column, st.container(border=True):
                chosen = st.session_state.get("view_packet") == row["id"]
                st.markdown(f"**{initials(row['company'])}** · {plain(row['title'])}")
                st.caption(f"{plain(row['company'])} · {row.get('score') or 0}/100 · {plain(row['status'])}")
                if st.button("Showing" if chosen else "Open", key=f"view_open_{row['id']}", disabled=chosen,
                             use_container_width=True):
                    st.session_state["view_packet"] = row["id"]
                    st.rerun()
    if len(packets) > len(ranked):
        st.caption(f"Showing the {len(ranked)} highest-scoring of {len(packets)} packets.")


def render_steps(view: dict) -> None:
    steps = view["steps"]
    st.progress(view["steps_done"] / len(steps), text=f"Step {view['steps_done']} of {len(steps)} done")
    for column, step in zip(st.columns(len(steps)), steps, strict=True):
        column.markdown(f"{STATE_ICON.get(step['state'], '⚪')} **{step['label']}**")
        if step.get("detail"):
            column.caption(plain(step["detail"]))


def render_documents(view: dict) -> None:
    cv, letter = view["documents"]["cv"], view["documents"]["letter"]
    left, right = st.columns(2)
    with left:
        version = f" v{cv['version']}" if cv.get("version") else ""
        st.markdown(f"📄 **CV{version}** · truth check: {'passed' if cv.get('truth_check_passed') else 'not passed'}")
        with st.container(border=True, height=520):
            if cv.get("markdown"):
                st.markdown(cv["markdown"])  # built only from your own CV (reordered and selected)
            else:
                st.caption("No tailored CV for this packet yet.")
        if cv.get("pdf_available"):
            offer_download("Download this CV (PDF)", f"/api/v1/applications/{view['application_id']}/cv",
                           f"tailored_cv_{view['application_id']}.pdf", f"view_cv_{view['application_id']}",
                           {"format": "pdf"})
    with right:
        st.markdown("✉️ **Email**" if letter["kind"] == "email" else "✉️ **Cover letter**")
        with st.container(border=True, height=520):
            if letter["kind"] == "email":
                st.caption(f"To: {plain(letter.get('recipient'))} · Subject: {plain(letter.get('subject'))}")
            if letter.get("text"):
                plain_paragraphs(letter["text"])
            else:
                st.caption("No letter for this packet yet.")


def render_review(review: dict) -> None:
    st.markdown("🧐 **Second reviewer**")
    verdict = review.get("verdict")
    if verdict == "pass":
        st.success("Pass")
    elif verdict == "pass_with_notes":
        st.info("Pass, with notes")
    elif verdict == "hold":
        st.error("Hold: fix the issues below first")
    else:
        st.caption("Not reviewed yet.")
    for issue in review.get("issues", []):
        st.markdown(f"⛔ {plain(issue)}")
    for note in review.get("notes", []):
        st.markdown(f"💬 {plain(note)}")
    for revision in review.get("revisions", []):
        st.markdown(f"✏️ Changed: {plain(revision)}")


def render_ats(view: dict) -> None:
    ats, experience = view["ats"], view["experience"]
    st.markdown("🤖 **ATS check**")
    status = ats.get("status")
    if view["channel"] in {"local_email_draft", "speculative_email"}:
        st.caption("Not needed for an email.")
    elif status == "pass":
        st.success(f"ATS readable · {ats.get('pages')} page(s) · {ats.get('characters')} characters")
    elif status == "fail":
        st.error("Not ATS readable")
    else:
        st.warning("Not checked (no PDF)")
    for problem in ats.get("problems") or []:
        st.markdown(f"⛔ {plain(problem)}")
    for warning in ats.get("warnings") or []:
        st.markdown(f"⚠️ {plain(warning)}")
    st.caption("Experience the posting asks for")
    for term in experience.get("prominent", []):
        st.markdown(f"✅ {plain(term)}")
    for term in experience.get("lower_down", []):
        st.markdown(f"☑️ {plain(term)} · lower down in the CV")
    for term in experience.get("left_out", []):
        st.markdown(f"❌ ~~{plain(term)}~~ · not in your history: left out")
    if not any(experience.get(key) for key in ("prominent", "lower_down", "left_out")):
        st.caption("The posting names no technologies to check.")


def render_verifier(view: dict) -> None:
    record = view.get("verification")
    st.markdown("🔎 **Verifier**")
    if not record:
        st.caption("Not run yet for this packet.")
    else:
        text = f"{record['verdict'].upper()} · {record['mode']} mode · {plain(record['completed_at'])[:19]}"
        {"pass": st.success, "hold": st.warning, "reject": st.error}.get(record["verdict"], st.info)(text)
        for name, check in record.get("checks", {}).items():
            st.markdown(f"{CHECK_ICON.get(check.get('status'), '⚪')} **{CHECK_LABELS.get(name, name)}** · "
                        f"{plain(check.get('reason'))}")
    owner_action("Run the verifier now (shadow mode: sends nothing)", f"view_verify_{view['application_id']}",
                 f"/api/v1/applications/{view['application_id']}/verify", {"mode": "shadow"},
                 success="Verifier run recorded (shadow mode; nothing was sent).", timeout=SCAN_TIMEOUT)


def render_interview_prep(view: dict) -> None:
    prep = view.get("interview_prep")
    with st.expander("🎤 Interview prep", expanded=bool(prep)):
        if prep:
            st.caption(f"{plain(prep.get('stage'))} pack · {prep.get('questions')} practice questions · "
                       f"written {plain(prep.get('created_at'))}")
            if prep.get("gaps"):
                st.markdown("Prepare an honest answer for: " + ", ".join(plain(gap) for gap in prep["gaps"]))
            for question in prep.get("questions_to_ask", []):
                st.markdown(f"❓ {plain(question)}")
            if prep.get("markdown"):
                st.code(prep["markdown"], language="markdown")
        else:
            st.caption("No interview pack yet. It is written automatically when the job reaches an interview.")
        owner_action("Prepare the interview pack now", f"view_prep_{view['application_id']}",
                     f"/api/v1/jobs/{view['job']['id']}/interview-prep",
                     success="Interview pack written to your private folder.")


def render_packet_view(view: dict) -> None:
    job = view["job"]
    head = st.columns([4, 1, 2])
    with head[0]:
        st.subheader(f"{initials(job['company'])} · {plain(job['title'])}")
        st.caption(f"{plain(job['company'])} · {plain(job['location'])} · packet #{view['application_id']} · "
                   f"{plain(view['status'])}")
    head[1].metric("Fit", f"{job['score']}/100", help=plain(job.get("explanation")) or None)
    with head[2]:
        st.markdown(f"**{plain(job['eligibility_status'])}** ({job.get('eligibility_confidence') or 0:.2f})")
        if job.get("eligibility_quote"):
            st.caption(f"“{plain(job['eligibility_quote'])}”")
        if job.get("application_url"):
            st.link_button("Open the employer's page", job["application_url"])
    render_steps(view)
    render_documents(view)
    columns = st.columns(3)
    with columns[0], st.container(border=True):
        render_review(view["review"])
    with columns[1], st.container(border=True):
        render_ats(view)
    with columns[2], st.container(border=True):
        render_verifier(view)
    render_interview_prep(view)
    st.caption("Approve, revoke or dismiss this packet in the Decision queue. Nothing here sends or submits anything.")


with tab_decisions:
    if st.session_state.get("decision_flash"):
        st.success(st.session_state.pop("decision_flash"))
    try:
        queue = get("/api/v1/decisions")
    except LoginRequired:
        raise
    except Exception as exc:  # noqa: BLE001
        queue = None
        st.warning(f"Decision queue unavailable: {error_detail(exc)}")
    if queue is not None:
        counts = queue.get("counts", {})
        labels = {
            "identity": "Employer identity", "eligibility": "Eligibility review", "packets": "Packets to review",
            "missing_answers": "Missing answers", "awaiting_submission": "Awaiting submission",
            "attempts": "Failed / uncertain attempts",
        }
        columns = st.columns(len(labels))
        for column, (key, label) in zip(columns, labels.items(), strict=True):
            column.metric(label, counts.get(key, 0))
        sections = queue.get("sections", {})
        if sections.get("attempts"):
            st.subheader("Failed and uncertain application attempts")
            for item in sections["attempts"]:
                render_attempt(item)
        st.subheader("Employers requiring identity confirmation")
        for index, item in enumerate(sections.get("identity", [])):
            render_identity(item, index)
        if not sections.get("identity"):
            st.caption("No strong job is waiting on an employer identity.")
        if queue.get("verified_employers"):
            with st.expander("Verified employers behind open packets (review or revoke)"):
                for index, employer in enumerate(queue["verified_employers"]):
                    render_revocable(employer, index)
        st.subheader("Jobs requiring eligibility review")
        for item in sections.get("eligibility", [])[:50]:
            render_eligibility(item)
        if not sections.get("eligibility"):
            st.caption("No strong job is waiting on an eligibility review.")
        st.subheader("Missing candidate answers")
        for item in sections.get("missing_answers", []):
            render_answers(item)
        if not sections.get("missing_answers"):
            st.caption("No packet is missing a required answer.")
        st.subheader("Packets ready for review")
        for item in sections.get("packets", []):
            render_packet(item, "queue")
        if not sections.get("packets"):
            st.caption("No packet is waiting for review.")
        st.subheader("Applications awaiting submission")
        for item in sections.get("awaiting_submission", []):
            with st.expander(f"#{item['application_id']} {item['company']} · {item['title']}"):
                st.caption(item.get("note", ""))
                st.code(f".venv/bin/python scripts/form_assist.py --application-id {item['application_id']}",
                        language="bash")
                st.caption("Preview: fills verified fields; every submission is blocked and no file is uploaded.")
                st.code(f".venv/bin/python scripts/form_assist.py --application-id {item['application_id']} --assist",
                        language="bash")
                st.caption("Assisted attempt (needs ASSISTED_SUBMIT_ENABLED=true and DRY_RUN=false): identity and "
                           "vacancy are re-checked and an offline filled copy is shown for reference (it cannot "
                           "send anything). You submit in your own browser at the official URL, then record it here.")
        if not sections.get("awaiting_submission"):
            st.caption("No approved packet is waiting for submission.")

with tab_packet_view:
    if st.session_state.get("packet_flash"):
        st.success(st.session_state.pop("packet_flash"))
    render_outcome_bars(stats)
    try:
        packet_rows = get("/api/v1/applications", {"limit": 500})
    except LoginRequired:
        raise
    except Exception as exc:  # noqa: BLE001
        packet_rows = []
        st.warning(f"Packets unavailable: {error_detail(exc)}")
    if not packet_rows:
        st.info("No packet has been prepared yet. Strong, India-eligible matches get one automatically.")
    else:
        st.markdown("**Pick one**")
        render_packet_cards(packet_rows)
        try:
            packet_view = get(f"/api/v1/applications/{st.session_state['view_packet']}/view")
        except LoginRequired:
            raise
        except Exception as exc:  # noqa: BLE001
            packet_view = None
            st.warning(f"This packet could not be loaded: {error_detail(exc)}")
        if packet_view:
            render_packet_view(packet_view)

with tab_funnel:
    window = st.selectbox("Window", ["All time", "Last 1 day", "Last 7 days", "Last 30 days"], key="funnel_window")
    days = {"All time": None, "Last 1 day": 1, "Last 7 days": 7, "Last 30 days": 30}[window]
    try:
        funnel = get("/api/v1/funnel", {"days": days} if days else None)
    except LoginRequired:
        raise
    except Exception as exc:  # noqa: BLE001
        funnel = None
        st.warning(f"Funnel unavailable: {error_detail(exc)}")
    if funnel is not None:
        names = {
            "discovered": "Discovered", "duplicate": "Duplicate", "closed": "Closed",
            "unverified_employer": "Unverified employer", "india_ineligible": "India-ineligible",
            "unknown_eligibility": "Unknown eligibility", "experience_policy_failure": "Experience policy",
            "strong_match": "Strong matches", "packets_prepared": "Packets prepared",
            "packets_awaiting_approval": "Awaiting approval",
        }
        funnel_counts = funnel.get("counts", {})
        for start in range(0, len(names), 5):
            columns = st.columns(5)
            for column, (key, label) in zip(columns, list(names.items())[start:start + 5], strict=False):
                column.metric(label, funnel_counts.get(key, 0))
        st.caption(funnel.get("note", ""))
        detail = funnel.get("detail", {})
        reasons = detail.get("top_blocked_reasons") or []
        if reasons:
            st.markdown("**Most common blocking reasons**")
            st.dataframe(pd.DataFrame(reasons, columns=["reason", "jobs"]), use_container_width=True, hide_index=True)
        with st.expander("Detail"):
            st.json({key: value for key, value in detail.items() if key != "top_blocked_reasons"})

with tab_jobs:
    row1 = st.columns([2, 2, 1.4, 1.8, 1.8, 1])
    title_filter = row1[0].text_input("Title contains", placeholder="AI Engineer")
    company_filter = row1[1].text_input("Company contains")
    source_filter = row1[2].selectbox("Source", ["All", *SOURCES])
    eligibility_filter = row1[3].selectbox("Eligibility", ELIGIBILITY)
    pipeline_filter = row1[4].selectbox("Application status", PIPELINE)
    min_score = row1[5].number_input("Min score", min_value=0, max_value=100, value=0, step=5)
    row2 = st.columns([1.4, 1.4, 1.4, 1.2, 1.2, 1.2, 1.2])
    country_filter = row2[0].text_input("Country/location contains", placeholder="India")
    remote_filter = row2[1].selectbox("Remote arrangement", ["All", "remote", "hybrid", "onsite", "unknown"])
    seniority_filter = row2[2].selectbox(
        "Seniority", ["All", "intern", "junior", "mid", "unknown", "senior", "lead", "staff", "principal"]
    )
    max_years = row2[3].number_input("Max years required", min_value=0, max_value=20, value=0, help="0 = any")
    stage_filter = row2[4].selectbox("Funding stage", ["All", "pre-seed", "seed", "Series A", "Series B"])
    company_max_size = row2[5].number_input("Max company size", min_value=0, max_value=1_000_000, value=0, step=10)
    toggles = row2[6]
    startup_only = toggles.checkbox("Startups only")
    relevant_only = toggles.checkbox("AI/ML roles only", value=True)

    params: dict = {"min_score": min_score, "limit": 1000}
    for key, value in (
        ("title", title_filter),
        ("company", company_filter),
        ("country", country_filter),
    ):
        if value:
            params[key] = value
    for key, value in (
        ("source", source_filter),
        ("eligibility", eligibility_filter),
        ("pipeline_status", pipeline_filter),
        ("remote_type", remote_filter),
        ("seniority", seniority_filter),
        ("company_stage", stage_filter),
    ):
        if value != "All":
            params[key] = value
    if max_years:
        params["max_years_required"] = max_years
    if company_max_size:
        params["company_max_size"] = company_max_size
    if startup_only:
        params["startup_only"] = True
    if relevant_only:
        params["relevant_only"] = True
    try:
        jobs = get("/api/v1/jobs", params)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Could not load jobs: {error_detail(exc)}")
        jobs = []
    if jobs:
        frame = pd.DataFrame(jobs)
        columns = [
            c
            for c in [
                "score", "title", "company", "location", "remote_type", "seniority", "min_years_required",
                "company_size", "company_stage", "source", "eligibility_status", "eligibility_confidence",
                "pipeline_status", "official_vacancy_status", "status", "source_attribution_url",
            ]
            if c in frame.columns
        ]
        column_config = {}
        if "source_attribution_url" in columns:
            column_config["source_attribution_url"] = st.column_config.LinkColumn(
                "Attribution", display_text="Jobs by Adzuna"
            )
        st.dataframe(frame[columns], column_config=column_config, use_container_width=True, hide_index=True, height=480)
        selected_id = st.selectbox(
            "Inspect a job",
            [row["id"] for row in jobs],
            format_func=lambda item: next(f"{r['score']:>3} · {r['title']} — {r['company']}" for r in jobs if r["id"] == item),
        )
        detail = get(f"/api/v1/jobs/{selected_id}")
        col_a, col_b = st.columns(2)
        with col_a:
            st.markdown(f"### {detail['title']} — {detail['company']}")
            st.write(
                f"Score **{detail['score']}/100** ({detail['match_details'].get('band', '')}) · "
                f"Eligibility **{detail['eligibility_status']}** (confidence {detail.get('eligibility_confidence', 0):.2f}) · "
                f"Pipeline **{detail.get('pipeline_status')}**"
            )
            if detail.get("rejection_reason"):
                st.warning(f"Why this is held: {detail['rejection_reason']}")
            st.write(detail["eligibility_reason"])
            quote = (detail.get("eligibility_details") or {}).get("evidence_quote")
            if quote:
                st.markdown(f"> {quote}")
            st.markdown("**Match explanation**")
            st.write(detail["match_details"].get("explanation", ""))
            missing = detail["match_details"].get("missing_required") or []
            if missing:
                st.caption("Missing required: " + ", ".join(missing))
            with st.expander("Score breakdown"):
                st.json(detail["score_breakdown"])
            outcome = st.selectbox("Record an outcome", ["—", "SUBMITTED", "INTERVIEW", "OFFER", "REJECTED", "CLOSED"],
                                   key=f"outcome_{selected_id}")
            if outcome != "—" and st.button("Save outcome", key=f"save_outcome_{selected_id}"):
                try:
                    post(f"/api/v1/jobs/{selected_id}/status", {"status": outcome})
                    st.rerun()
                except Exception as exc:  # noqa: BLE001
                    st.error(error_detail(exc))
        with col_b:
            st.markdown("**Eligibility evidence**")
            st.json(detail["eligibility_evidence"])
            if detail.get("application_url"):
                st.link_button("Open official application page", detail["application_url"])
            if detail.get("source_url"):
                st.link_button("Open credited source listing", detail["source_url"])
            if not detail.get("application_url") or detail.get("official_vacancy_status") != "open":
                st.caption(
                    "No open employer application page is verified yet. Open the source listing, follow it to the "
                    "employer's own page, and paste that URL here (job boards, LinkedIn and Indeed are refused)."
                )
                official = st.text_input("Employer's application URL", key=f"official_{selected_id}")
                confirmed_open = st.checkbox(
                    "I opened this employer page myself and the vacancy is open (valid for 72 hours)",
                    key=f"confirmed_open_{selected_id}",
                )
                if official and st.button("Save and re-check this job", key=f"save_official_{selected_id}"):
                    try:
                        result = post(
                            f"/api/v1/jobs/{selected_id}/official-url",
                            {"url": official, "confirmed_open": bool(confirmed_open)},
                            timeout=SCAN_TIMEOUT,
                        )
                        st.success(f"Saved. Pipeline status: {result['pipeline_status']}. {result.get('reason') or ''}")
                        st.rerun()
                    except Exception as exc:  # noqa: BLE001
                        st.error(error_detail(exc))
            if detail.get("pipeline_transitions"):
                st.markdown("**Status history**")
                st.dataframe(pd.DataFrame(detail["pipeline_transitions"]).head(12), use_container_width=True, hide_index=True)
    else:
        st.info("No jobs match these filters yet. Run discovery from the sidebar.")

with tab_applications:
    st.info(
        "Packets and emails are prepared locally. Approving records your decision for that exact content; "
        "it does not send anything. Submission and sending stay blocked until DRY_RUN is false and the matching "
        "*_ENABLED switch is on. "
        f"{stats.get('eligible_below_application_threshold', 0)} eligible jobs are below the score threshold."
    )
    if gmail_status.get("connected"):
        st.success("Gmail connected (drafts). " + str(gmail_status.get("capability", "")))
    elif gmail_status.get("configured"):
        if st.button("Connect Gmail", key="gmail_connect_ticket"):
            # A single-use, two-minute link: a browser navigation cannot carry the bearer token.
            st.session_state["gmail_connect_path"] = post("/api/v1/gmail/connect-ticket")["path"]
        if st.session_state.get("gmail_connect_path"):
            st.link_button("Open Google consent (link valid once, for 2 minutes)",
                           f"{BROWSER_API_BASE}{st.session_state.pop('gmail_connect_path')}")
    else:
        st.caption("Gmail is optional. See docs/GMAIL_SETUP.md to add a Google OAuth client.")
    try:
        applications = get("/api/v1/applications", {"limit": 500})
    except Exception as exc:  # noqa: BLE001
        applications = []
        st.warning(f"Application queue unavailable: {error_detail(exc)}")
    if applications:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "id": row["id"], "company": row["company"], "title": row["title"], "channel": row["channel"],
                        "status": row["status"], "recipient": row.get("recipient", ""),
                        "gmail_draft": bool(row.get("gmail_draft_id")), "sent_at": row.get("sent_at"),
                        "next_action": row.get("next_action", ""),
                    }
                    for row in applications
                ]
            ),
            use_container_width=True,
            hide_index=True,
        )
        selected_application_id = st.selectbox(
            "Open a packet",
            [row["id"] for row in applications],
            format_func=lambda item: next(f"#{r['id']} {r['company']} · {r['title']} · {r['channel']} · {r['status']}"
                                          for r in applications if r["id"] == item),
        )
        packet = get(f"/api/v1/applications/{selected_application_id}")
        is_email = packet["channel"] in {"local_email_draft", "speculative_email"}
        action = "email_send" if is_email else "application_submit"
        st.write(f"Status: **{packet['status']}** · Next: {packet.get('next_action') or '—'}")
        for problem in packet.get("identity_problems") or []:
            st.error(problem)
        permission = packet.get("permission", {})
        st.caption(
            f"{action}: {'ALLOWED' if permission.get('allowed') else 'blocked'} — "
            + "; ".join(permission.get("reasons", []))
        )
        if packet.get("application_url"):
            st.link_button("Open employer application page", packet["application_url"])
        if is_email:
            st.text_input("To", value=packet.get("recipient", ""), disabled=True)
            st.text_input("Subject", value=packet.get("subject", ""), disabled=True)
            st.text_area("Email", value=packet.get("body", ""), height=260, disabled=True)
            evidence = (packet.get("result") or {}).get("evidence_used") or []
            if evidence:
                with st.expander("Evidence used in this email"):
                    st.json(evidence)
        else:
            st.text_area("Cover letter", value=packet.get("cover_letter", ""), height=260, disabled=True)
            with st.expander("Prepared answers (manual ones are blank on purpose)"):
                st.json(packet.get("answers", {}))
            unresolved = ((packet.get("result") or {}).get("packet") or {}).get("unresolved_questions") or []
            if unresolved:
                st.caption("Answer personally: " + ", ".join(unresolved))
            st.code(
                f".venv/bin/python scripts/form_assist.py --application-id {packet['id']}",
                language="bash",
            )
            st.caption("Runs on your Mac in a visible browser that is cut off from the network before anything "
                       "is filled: nothing in it can be sent. Add --assist on an approved packet to reserve the "
                       "attempt; you then submit in your own browser and record the outcome here.")
            if packet.get("attempts"):
                with st.expander("Application attempts"):
                    st.json(packet["attempts"])
        tailored = packet.get("tailored_cv")
        if tailored:
            st.markdown(
                f"**Tailored CV v{tailored['version']}** — truth check: "
                f"{'passed' if (tailored.get('truth_check') or {}).get('passed') else 'FAILED'}; "
                f"material change: {tailored.get('material_change')}; review: {tailored.get('review_status')}"
            )
            cols = st.columns(3)
            for column, fmt in zip(cols, ("pdf", "docx", "md"), strict=True):
                with column:
                    offer_download(f"Download {fmt.upper()}", f"/api/v1/applications/{packet['id']}/cv",
                                   f"tailored_cv_{packet['id']}.{fmt}", f"cv_{packet['id']}_{fmt}", {"format": fmt})
            with st.expander("What changed vs. the original CV"):
                st.json(tailored.get("changes", {}))
        buttons = st.columns(4)
        if buttons[0].button("Approve this exact content", key=f"approve_{packet['id']}", use_container_width=True,
                             disabled=bool(packet.get("identity_problems"))):
            try:
                result = post(f"/api/v1/applications/{packet['id']}/approve", {"action": action})
                st.success(f"Approved. External action now: {'allowed' if result['permission_now']['allowed'] else 'still blocked'}.")
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(error_detail(exc))
        if buttons[1].button("Revoke approval", key=f"revoke_{packet['id']}", use_container_width=True):
            try:
                post(f"/api/v1/applications/{packet['id']}/approve", {"action": action, "decision": "revoked"})
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(error_detail(exc))
        if buttons[2].button("Dismiss", key=f"dismiss_{packet['id']}", use_container_width=True):
            try:
                post(f"/api/v1/applications/{packet['id']}/review", {"decision": "dismissed"})
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(error_detail(exc))
        if is_email:
            if not packet.get("gmail_draft_id"):
                if gmail_status.get("connected") and buttons[3].button(
                    "Create Gmail draft (unsent)", key=f"gmail_{packet['id']}", use_container_width=True
                ):
                    try:
                        post(f"/api/v1/applications/{packet['id']}/review", {"decision": "reviewed"})
                        post(f"/api/v1/applications/{packet['id']}/gmail-draft")
                        st.success("Gmail draft created. It has not been sent.")
                        st.rerun()
                    except Exception as exc:  # noqa: BLE001
                        st.error(error_detail(exc))
            elif buttons[3].button(
                "Send via Gmail", key=f"send_{packet['id']}", disabled=not permission.get("allowed"),
                use_container_width=True,
            ):
                try:
                    post(f"/api/v1/applications/{packet['id']}/send-email")
                    st.success("Gmail confirmed the message as sent.")
                    st.rerun()
                except Exception as exc:  # noqa: BLE001
                    st.error(error_detail(exc))
        with st.expander("Status and approval history"):
            st.json({"transitions": packet.get("transitions", []), "approvals": packet.get("approvals", [])})
    else:
        st.info("No packet has cleared every gate yet. Held jobs show their reason in the Jobs tab.")

with tab_companies:
    try:
        research = get("/api/v1/company-research", {"limit": 500})
        rows = [
            {
                "company": row["company"],
                "status": row["status"],
                "domain": row["domain"],
                "careers_url": row["careers_url"],
                "about": str((row["research"] or {}).get("about", ""))[:160],
                "headquarters": (row["research"] or {}).get("headquarters", ""),
                "remote_policy": str((row["research"] or {}).get("remote_policy", ""))[:120],
                "india_hiring": (row["research"] or {}).get("india_hiring", ""),
                "speculative": (row["research"] or {}).get("speculative_status", ""),
                "careers_email": (row["research"] or {}).get("careers_email", ""),
                "researched_at": (row["research"] or {}).get("researched_at", ""),
            }
            for row in research
        ]
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        names = [row["company"] for row in research if row["status"] == "researched"]
        if names:
            pick = st.selectbox("Company detail", names)
            st.json(next(row for row in research if row["company"] == pick))
    except Exception as exc:  # noqa: BLE001
        st.warning(f"Company research unavailable: {error_detail(exc)}")

with tab_contacts:
    try:
        st.markdown("**Published recruitment contacts** (never guessed)")
        st.dataframe(pd.DataFrame(get("/api/v1/contacts", {"limit": 500})), use_container_width=True, hide_index=True)
        st.markdown("**Official forms**")
        st.dataframe(pd.DataFrame(get("/api/v1/contact-forms")), use_container_width=True, hide_index=True)
        st.markdown("**Employer ATS boards (company-first discovery)**")
        st.dataframe(pd.DataFrame(get("/api/v1/ats-boards")), use_container_width=True, hide_index=True)
    except Exception as exc:  # noqa: BLE001
        st.warning(f"Contacts unavailable: {error_detail(exc)}")

with tab_sources:
    try:
        health_rows = get("/api/v1/sources/health")
        st.dataframe(pd.DataFrame(health_rows["sources"]), use_container_width=True, hide_index=True)
        with st.expander("Source registry and sources not implemented"):
            st.json({"registry": health_rows["registry"], "not_implemented": health_rows["not_implemented"]})
    except Exception as exc:  # noqa: BLE001
        st.warning(f"Source health unavailable: {error_detail(exc)}")

with tab_agents:
    try:
        agent_report = get("/api/v1/health/agents")
    except LoginRequired:
        raise
    except Exception as exc:  # noqa: BLE001
        agent_report = None
        st.warning(f"Agent health unavailable: {error_detail(exc)}")
    if agent_report is not None:
        agents = agent_report.get("agents", {})
        by_state = {state: sum(1 for entry in agents.values() if entry.get("status") == state)
                    for state in ("ok", "degraded", "failing", "idle")}
        discovery = agent_report.get("discovery", {})
        outbound = agent_report.get("outbound", {})
        numbers = st.columns(7)
        numbers[0].metric("Agents OK", by_state["ok"])
        numbers[1].metric("Degraded", by_state["degraded"])
        numbers[2].metric("Failing", by_state["failing"])
        numbers[3].metric("Jobs found (24 h)", discovery.get("discovered_24h", 0))
        numbers[4].metric("Uncertain attempts", outbound.get("uncertain_attempts", 0)
                          + outbound.get("send_uncertain_packets", 0))
        numbers[5].metric("Workflow errors (24 h)", agent_report.get("workflow_errors_24h", 0))
        numbers[6].metric("Inbox synced", "never" if not (agent_report.get("inbox") or {}).get("last_sync")
                          else str(agent_report["inbox"]["last_sync"])[:16])
        if discovery.get("failing_sources"):
            st.warning("Failing sources (24 h): " + ", ".join(plain(name) for name in discovery["failing_sources"]))
        st.markdown("**Supervisor checks** (a tripped check turns the emergency stop on; only you turn it off)")
        for breaker in agent_report.get("breakers", []):
            label = BREAKER_LABELS.get(breaker.get("name"), plain(breaker.get("name")))
            if breaker.get("tripped"):
                st.error(f"⛔ {label}: {plain(breaker.get('reason'))}")
            else:
                st.markdown(f"✅ {label}: clear")
            if breaker.get("anomaly"):
                st.warning(plain(breaker["anomaly"]))
        st.markdown("**Agents** (last 24 hours)")
        names = list(agents)
        for start in range(0, len(names), 4):
            for column, name in zip(st.columns(4), names[start:start + 4], strict=False):
                entry = agents[name]
                with column, st.container(border=True):
                    st.markdown(f"{AGENT_ICON.get(entry.get('status'), '⚪')} **{plain(name)}**")
                    st.caption(f"{entry.get('runs_24h', 0)} run(s), {entry.get('failed_24h', 0)} failed · "
                               f"last {plain(str(entry.get('last_run') or 'never')[:16])}")
                    if entry.get("last_error"):
                        st.caption(f"Last error: {plain(entry['last_error'])}")
        if not names:
            st.caption("No agent has run yet.")
    try:
        shadow = get("/api/v1/verification/shadow-report")
    except LoginRequired:
        raise
    except Exception as exc:  # noqa: BLE001
        shadow = None
        st.warning(f"Shadow-mode report unavailable: {error_detail(exc)}")
    if shadow is not None:
        with st.container(border=True):
            st.markdown("**Shadow mode: the measured criteria to go live**")
            evaluated = shadow.get("evaluated", 0)
            st.progress(min(evaluated / 50, 1.0), text=f"{evaluated} of 50 opportunities evaluated")
            for key, label in CRITERIA_LABELS.items():
                item = (shadow.get("criteria") or {}).get(key, {})
                value = item.get("value")
                shown = "" if isinstance(value, dict) else f" ({plain(value)})"
                st.markdown(f"{'✅' if item.get('met') else '⬜'} {label}{shown}")
            if shadow.get("shadow_exit_ready"):
                st.success("Every criterion is met. Going live still needs the independent review.")
            else:
                st.caption(plain(shadow.get("note", "")))
            if shadow.get("held_by_check"):
                st.caption("Held most often by: " + ", ".join(
                    f"{CHECK_LABELS.get(name, plain(name))} ({count})" for name, count in shadow["held_by_check"].items()))
    try:
        leads = get("/api/v1/inbox/naukri-leads")
    except LoginRequired:
        raise
    except Exception:  # noqa: BLE001 - the inbox is optional
        leads = []
    st.markdown("**Naukri alert leads** (title and company only; they become jobs only once an official "
                "employer posting is found)")
    if leads:
        st.dataframe(pd.DataFrame(leads)[["title", "company", "received_at"]], use_container_width=True,
                     hide_index=True)
    else:
        st.caption("None yet. They arrive once the read-only Gmail inbox is connected and synced.")
    with st.expander("Agent task log"):
        st.dataframe(pd.DataFrame(stats.get("agent_health", [])), use_container_width=True, hide_index=True)
        try:
            st.dataframe(pd.DataFrame(get("/api/v1/tasks", {"limit": 150})), use_container_width=True,
                         hide_index=True)
        except Exception as exc:  # noqa: BLE001
            st.warning(f"Agent log unavailable: {error_detail(exc)}")

with tab_followups:
    try:
        st.dataframe(pd.DataFrame(get("/api/v1/follow-ups")), use_container_width=True, hide_index=True)
        if st.button("Check follow-ups now"):
            st.success(post("/api/v1/follow-ups/run"))
        if gmail_status.get("reply_tracking_ready") and st.button("Check Gmail for replies"):
            st.success(post("/api/v1/gmail/sync-replies"))
    except Exception as exc:  # noqa: BLE001
        st.warning(f"Follow-ups unavailable: {error_detail(exc)}")
