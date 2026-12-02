from __future__ import annotations

import os

import httpx
import pandas as pd
import streamlit as st

API_BASE = os.getenv("JOB_HUNTER_API_URL", "http://127.0.0.1:8000").rstrip("/")
BROWSER_API_BASE = os.getenv("JOB_HUNTER_BROWSER_API_URL", "http://localhost:8000").rstrip("/")
TIMEOUT = 30.0
SCAN_TIMEOUT = 900.0


def get(path: str, params: dict | None = None):
    response = httpx.get(f"{API_BASE}{path}", params=params, timeout=TIMEOUT)
    response.raise_for_status()
    return response.json()


def post(
    path: str,
    body: dict | None = None,
    params: dict | None = None,
    timeout: float = TIMEOUT,
):
    response = httpx.post(f"{API_BASE}{path}", json=body, params=params, timeout=timeout)
    response.raise_for_status()
    return response.json()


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
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    return response.json()


st.set_page_config(page_title="YUVRAJ AI JOB HUNTER", page_icon="🧭", layout="wide")
st.title("YUVRAJ AI JOB HUNTER")
st.caption(
    "Local-first research and preparation. LinkedIn/Indeed are excluded; sending and submissions are off."
)

try:
    health = get("/api/v1/health")
    stats = get("/api/v1/stats")
    safety = get("/api/v1/safety")
except Exception as exc:  # noqa: BLE001
    st.error(
        f"The local API is unavailable at {API_BASE}. Start the API service first. ({type(exc).__name__})"
    )
    st.stop()

try:
    gmail_status = get("/api/v1/gmail/status")
except Exception:
    gmail_status = {"configured": False, "connected": False, "capability": "create_drafts_only"}

with st.sidebar:
    st.header("Controls")
    stop = st.toggle(
        "Emergency stop",
        value=safety["emergency_stop"],
        help="Blocks new scans and all preparation. This does not delete data.",
    )
    if stop != safety["emergency_stop"]:
        post("/api/v1/safety/emergency-stop", params={"enabled": str(stop).lower()})
        st.rerun()
    st.write(f"Dry run: **{safety['dry_run']}**")
    st.write(f"Application submission: **{'enabled' if safety['auto_submit_enabled'] else 'off'}**")
    st.write(f"Email sending: **{'enabled' if safety['email_send_enabled'] else 'off'}**")
    st.write(f"Contact forms: **{'enabled' if safety['contact_form_submit_enabled'] else 'off'}**")
    st.write(f"Follow-up sending: **{'enabled' if safety['follow_up_send_enabled'] else 'off'}**")
    st.caption(
        "Preparation threshold: "
        f"{health['min_application_score']}/100 plus confirmed India eligibility and QA pass."
    )
    st.divider()
    st.subheader("Discovery")
    sources = st.multiselect(
        "Public sources",
        [
            "jobicy",
            "remotive",
            "arbeitnow",
            "startupjobs",
            "hackernews",
            "greenhouse",
            "lever",
            "ashby",
            "smartrecruiters",
            "workable",
            "personio",
        ],
        default=[
            "startupjobs",
            "hackernews",
            "jobicy",
            "remotive",
            "arbeitnow",
            "greenhouse",
            "lever",
            "ashby",
            "smartrecruiters",
            "workable",
            "personio",
        ],
    )
    scan_limit = st.slider("Per-source page cap", min_value=10, max_value=100, value=100, step=10)
    if st.button(
        "Run discovery now", type="primary", disabled=stop or not sources, use_container_width=True
    ):
        with st.spinner("Fetching public job feeds and applying safety gates…"):
            try:
                result = post(
                    "/api/v1/scan",
                    {"sources": sources, "limit_per_source": scan_limit},
                    timeout=SCAN_TIMEOUT,
                )
                st.success(
                    f"Scan complete: {result['discovered']} listings, {result['eligible']} India-eligible, {result['needs_review']} need review."
                )
                if result.get("source_errors"):
                    st.warning(result["source_errors"])
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(f"Discovery failed: {type(exc).__name__}")
    st.link_button(
        "Download 11-sheet workbook",
        f"{BROWSER_API_BASE}/api/v1/workbook",
        use_container_width=True,
    )

profile = None
if health["profile_imported"]:
    try:
        profile = get("/api/v1/profile")
        st.caption(
            f"Candidate profile: {profile['full_name']} · {profile['location']} · resume imported"
        )
    except Exception:
        pass
else:
    st.warning(
        "Import the authoritative resume before matching jobs. No candidate claims will be guessed."
    )
    resume_file = st.file_uploader(
        "Resume file (PDF, DOCX, TXT, or Markdown)", type=["pdf", "docx", "txt", "md"]
    )
    if resume_file and st.button("Import resume privately", type="primary"):
        try:
            imported = upload_resume(resume_file)
            st.success(f"Imported {imported['full_name']} into local private storage.")
            st.rerun()
        except Exception as exc:  # noqa: BLE001
            st.error(f"Resume import failed: {type(exc).__name__}")

metric_rows = [
    ("Jobs discovered today", "jobs_discovered_today"),
    ("International", "international_jobs"),
    ("Startups", "startups_discovered"),
    ("Companies researched", "companies_investigated"),
    ("Eligible", "eligible_opportunities"),
    ("Rejected", "rejected_opportunities"),
    ("Needs review", "needs_review"),
    ("Ready to review", "application_ready_jobs"),
    ("Applications prepared", "applications_prepared"),
    ("Speculative applications", "speculative_applications"),
    ("Direct HR emails", "direct_hr_emails"),
    ("Job-posted contacts", "job_posting_contacts"),
    ("Contact form submissions", "contact_form_submissions"),
    ("Applications completed", "applications_completed"),
    ("Replies", "replies_received"),
    ("Interviews", "interviews"),
    ("Follow-ups", "follow_up_queue"),
]
for start in range(0, len(metric_rows), 6):
    columns = st.columns(6)
    for column, (label, key) in zip(columns, metric_rows[start : start + 6], strict=True):
        column.metric(label, stats.get(key, 0))

st.divider()
filter_columns = st.columns([2, 1.4, 1.8, 1.6, 1.4, 1])
with filter_columns[0]:
    title_filter = st.text_input("Title contains", placeholder="AI Engineer")
with filter_columns[1]:
    source_filter = st.selectbox(
        "Source",
        [
            "All",
            "jobicy",
            "remotive",
            "arbeitnow",
            "startupjobs",
            "hackernews",
            "greenhouse",
            "lever",
            "ashby",
            "smartrecruiters",
        ],
    )
with filter_columns[2]:
    eligibility_filter = st.selectbox(
        "Eligibility",
        [
            "All",
            "CONFIRMED_REMOTE_INDIA",
            "CONFIRMED_INTERNATIONAL_CONTRACTOR",
            "CONFIRMED_INDIA_EOR",
            "UNKNOWN_REQUIRES_INVESTIGATION",
            "REJECTED_COUNTRY_RESTRICTION",
            "REJECTED_RELOCATION",
        ],
    )
with filter_columns[3]:
    status_filter = st.selectbox(
        "Status",
        ["All", "application_ready", "needs_review", "rejected", "not_selected", "needs_profile"],
    )
with filter_columns[4]:
    country_filter = st.text_input("Country contains", placeholder="India")
with filter_columns[5]:
    min_score = st.number_input("Min score", min_value=0, max_value=100, value=0, step=5)

size_columns = st.columns([1, 1, 4])
with size_columns[0]:
    company_min_size = st.number_input(
        "Min company size", min_value=0, max_value=1_000_000, value=0, step=10
    )
with size_columns[1]:
    company_max_size = st.number_input(
        "Max company size",
        min_value=0,
        max_value=1_000_000,
        value=0,
        step=10,
        help="0 means no upper size limit",
    )

params = {"min_score": min_score, "limit": 500}
if title_filter:
    params["title"] = title_filter
if source_filter != "All":
    params["source"] = source_filter
if eligibility_filter != "All":
    params["eligibility"] = eligibility_filter
if status_filter != "All":
    params["status"] = status_filter
if country_filter:
    params["country"] = country_filter
if company_min_size > 0:
    params["company_min_size"] = company_min_size
if company_max_size > 0:
    params["company_max_size"] = company_max_size

try:
    jobs = get("/api/v1/jobs", params)
except Exception as exc:  # noqa: BLE001
    st.error(f"Could not load jobs: {type(exc).__name__}")
    jobs = []

tab_jobs, tab_agents, tab_companies, tab_applications, tab_sources = st.tabs(
    ["Jobs", "Agent status", "Company research", "Applications & outreach", "Source health"]
)
with tab_jobs:
    if jobs:
        frame = pd.DataFrame(jobs)
        desired = [
            column
            for column in [
                "score",
                "title",
                "company",
                "country",
                "location",
                "company_size",
                "source",
                "eligibility_status",
                "quality_status",
                "status",
            ]
            if column in frame.columns
        ]
        st.dataframe(frame[desired], use_container_width=True, hide_index=True, height=540)
        selected_id = st.selectbox(
            "Inspect a job",
            [row["id"] for row in jobs],
            format_func=lambda item: next(
                f"{row['score']:>3} · {row['title']} — {row['company']}"
                for row in jobs
                if row["id"] == item
            ),
        )
        detail = get(f"/api/v1/jobs/{selected_id}")
        col_a, col_b = st.columns(2)
        with col_a:
            st.markdown(f"### {detail['title']} — {detail['company']}")
            st.write(
                f"Score: **{detail['score']}/100** · Eligibility: **{detail['eligibility_status']}**"
            )
            if detail.get("rejection_reason"):
                st.warning(f"Why this is held: {detail['rejection_reason']}")
            st.write(detail["eligibility_reason"])
            st.json(detail["score_breakdown"])
            if detail.get("status_history"):
                st.markdown("**Recent status history**")
                history_frame = pd.DataFrame(detail["status_history"])
                st.dataframe(
                    history_frame[
                        [
                            "changed_at",
                            "from_status",
                            "to_status",
                            "from_eligibility",
                            "to_eligibility",
                            "from_score",
                            "to_score",
                        ]
                    ].head(10),
                    use_container_width=True,
                    hide_index=True,
                )
        with col_b:
            st.markdown("**Evidence**")
            st.json(detail["eligibility_evidence"])
            if detail.get("application_url"):
                st.link_button("Open official application page", detail["application_url"])
            if detail.get("source_url"):
                st.link_button("Open credited source listing", detail["source_url"])
    else:
        st.info("No jobs match these filters yet. Run discovery from the sidebar.")

with tab_agents:
    st.dataframe(
        pd.DataFrame(stats.get("agent_execution_status", [])),
        use_container_width=True,
        hide_index=True,
    )
    try:
        st.dataframe(
            pd.DataFrame(get("/api/v1/tasks", {"limit": 100})),
            use_container_width=True,
            hide_index=True,
        )
    except Exception as exc:  # noqa: BLE001
        st.warning(f"Agent log unavailable: {type(exc).__name__}")

with tab_companies:
    try:
        st.dataframe(
            pd.DataFrame(get("/api/v1/company-research", {"limit": 300})),
            use_container_width=True,
            hide_index=True,
        )
        st.caption(
            f"Generic HR contacts found on official pages: {stats.get('direct_hr_emails', 0)}"
        )
    except Exception as exc:  # noqa: BLE001
        st.warning(f"Company research unavailable: {type(exc).__name__}")

with tab_applications:
    st.info(
        "n8n can prepare local packets and tailored drafts. It never sends a message or submits "
        "an application. Preparation requires confirmed India eligibility, a QA pass, and a score "
        f"of at least {health['min_application_score']}/100. "
        f"{stats.get('eligible_below_application_threshold', 0)} eligible jobs are currently "
        "below the score threshold."
    )
    if gmail_status["connected"]:
        st.success(
            "Gmail OAuth connected. A reviewed outreach draft can be copied with the imported "
            "resume attached; the app has no send action."
        )
    elif gmail_status["configured"]:
        st.link_button("Connect Gmail for drafts", f"{BROWSER_API_BASE}/api/v1/gmail/connect")
    else:
        st.caption(
            "Gmail drafts are optional. Add a Google OAuth Web client ID and secret to the "
            "ignored .env file to enable the connect button."
        )
    try:
        applications = get("/api/v1/applications", {"limit": 300})
        if applications:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "id": row["id"],
                            "company": row["company"],
                            "title": row["title"],
                            "channel": row["channel"],
                            "status": row["status"],
                            "review": (row.get("result") or {})
                            .get("human_review", {})
                            .get("decision", "pending"),
                        }
                        for row in applications
                    ]
                ),
                use_container_width=True,
                hide_index=True,
            )
            selected_application_id = st.selectbox(
                "Review a local packet",
                [row["id"] for row in applications],
                format_func=lambda item: next(
                    f"{row['company']} · {row['title']} · {row['channel']}"
                    for row in applications
                    if row["id"] == item
                ),
            )
            selected_application = next(
                row for row in applications if row["id"] == selected_application_id
            )
            result = selected_application.get("result") or {}
            with st.expander("Packet details", expanded=True):
                st.write(f"Status: **{selected_application['status']}**")
                if selected_application.get("application_url"):
                    st.link_button("Open employer page", selected_application["application_url"])
                recipient = result.get("recipient")
                evidence_url = result.get("evidence_url")
                if recipient:
                    st.write(f"Verified recipient: {recipient}")
                if evidence_url:
                    st.link_button("Contact evidence", evidence_url)
                if selected_application.get("subject"):
                    st.text_input("Subject", value=selected_application["subject"], disabled=True)
                if selected_application.get("body"):
                    st.text_area(
                        "Local draft",
                        value=selected_application["body"],
                        height=220,
                        disabled=True,
                    )
                if selected_application.get("resume_variant"):
                    st.write(f"Resume variant: {selected_application['resume_variant']}")
                if result.get("tailoring"):
                    st.markdown("**Verified resume evidence selected for this role**")
                    st.json(result["tailoring"])
                prior_review = result.get("human_review", {}).get("decision")
                if prior_review:
                    st.caption(f"Local review decision: {prior_review}")
                if selected_application["channel"] == "local_email_draft":
                    gmail_draft_id = result.get("gmail_draft_id")
                    if gmail_draft_id:
                        st.success("Gmail draft created and still unsent.")
                    elif not gmail_status["connected"]:
                        st.caption("Connect Gmail to copy this reviewed local draft into Gmail.")
                    elif prior_review != "reviewed":
                        st.caption("Mark this local draft reviewed before creating a Gmail draft.")
                    elif st.button(
                        "Create Gmail draft (unsent)",
                        key=f"gmail_draft_{selected_application_id}",
                        use_container_width=True,
                    ):
                        try:
                            post(f"/api/v1/applications/{selected_application_id}/gmail-draft")
                            st.success("Created a Gmail draft. It has not been sent.")
                            st.rerun()
                        except Exception as exc:  # noqa: BLE001
                            st.error(f"Gmail draft creation failed: {type(exc).__name__}")
                decision_column, skip_column = st.columns(2)
                with decision_column:
                    if st.button(
                        "Mark reviewed",
                        key=f"review_{selected_application_id}",
                        use_container_width=True,
                    ):
                        post(
                            f"/api/v1/applications/{selected_application_id}/review",
                            {"decision": "reviewed"},
                        )
                        st.rerun()
                with skip_column:
                    if st.button(
                        "Dismiss from review",
                        key=f"dismiss_{selected_application_id}",
                        use_container_width=True,
                    ):
                        post(
                            f"/api/v1/applications/{selected_application_id}/review",
                            {"decision": "dismissed"},
                        )
                        st.rerun()
        else:
            st.info(
                "No application packets have crossed every gate yet. Jobs that miss a gate stay "
                "in the Jobs tab with the reason shown in their details."
            )
        st.caption(
            "Marking a packet reviewed records a local decision only. It does not authorize or "
            "trigger a send, upload, or application submission."
        )
    except Exception as exc:  # noqa: BLE001
        st.warning(f"Application queue unavailable: {type(exc).__name__}")

with tab_sources:
    st.dataframe(
        pd.DataFrame(
            [{"source": key, **value} for key, value in stats.get("source_health", {}).items()]
        ),
        use_container_width=True,
        hide_index=True,
    )
    st.caption(
        "Remotive listings are delayed; Jobicy listings are credited and request-limited. See project documentation for each adapter's source terms."
    )
