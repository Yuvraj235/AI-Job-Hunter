from __future__ import annotations

import os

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
                f"- Application submission: **{'enabled' if safety['auto_submit_enabled'] else 'off'}**",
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
    ["Jobs", "Applications & outreach", "Company research", "Contacts & forms", "Source health", "Agents", "Follow-ups"]
)
tab_jobs, tab_applications, tab_companies, tab_contacts, tab_sources, tab_agents, tab_followups = tabs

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
                "pipeline_status", "official_vacancy_status", "status",
            ]
            if c in frame.columns
        ]
        st.dataframe(frame[columns], use_container_width=True, hide_index=True, height=480)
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
            st.caption("Runs on your Mac in a visible browser, pre-fills verified fields, stops at CAPTCHA/login, never submits unless permitted.")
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
        if buttons[0].button("Approve this exact content", key=f"approve_{packet['id']}", use_container_width=True):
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
    st.dataframe(pd.DataFrame(stats.get("agent_health", [])), use_container_width=True, hide_index=True)
    try:
        st.dataframe(pd.DataFrame(get("/api/v1/tasks", {"limit": 150})), use_container_width=True, hide_index=True)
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
