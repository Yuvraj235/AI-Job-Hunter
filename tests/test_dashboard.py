"""The dashboard renders against a fake local API without errors."""

from pathlib import Path

import httpx
import pytest

streamlit_testing = pytest.importorskip("streamlit.testing.v1")

DASHBOARD = Path(__file__).resolve().parents[1] / "job_hunter" / "dashboard.py"
JOB = {
    "id": 1, "source": "himalayas", "title": "AI Engineer", "company": "Example AI", "location": "Remote (India)",
    "country": "India", "remote_type": "remote", "company_size": 20, "company_stage": "seed", "is_startup": True,
    "eligibility_status": "ELIGIBLE_CONFIRMED", "eligibility_reason": "Remote India", "eligibility_confidence": 0.95,
    "quality_status": "pass", "score": 88, "score_breakdown": {}, "status": "application_ready",
    "pipeline_status": "AWAITING_APPROVAL", "seniority": "junior", "min_years_required": 1,
    "official_vacancy_status": "open", "source_url": "https://himalayas.app/x", "application_url": "https://jobs.ashbyhq.com/x/1",
}
RESPONSES = {
    "/api/v1/system/status": {"profile_imported": True, "min_application_score": 70, "min_eligibility_confidence": 0.8},
    "/api/v1/stats": {
        "jobs_discovered": 1, "eligible_confirmed": 1, "daily_quota": {"limit": 20, "prepared_today": 1},
        "scheduler": {"overdue": True, "last_scan_at": None, "schedule": "Weekdays", "next_run": "x"},
        "failed_workflows": {"scan_failures_today": 0, "failed_agent_tasks_24h": 1},
        "source_health_history": [{"source": "remoteok", "reliability": 0.2}],
        "agent_health": [{"agent": "CVMatchingAgent", "total": 3, "failed": 0, "failed_24h": 0}],
    },
    "/api/v1/safety": {"emergency_stop": False, "dry_run": True, "auto_submit_enabled": False,
                       "email_send_enabled": False, "contact_form_submit_enabled": False,
                       "follow_up_send_enabled": False},
    "/api/v1/gmail/status": {"configured": False, "connected": False},
    "/api/v1/profile": {"full_name": "Candidate", "location": "Noida, India"},
    "/api/v1/jobs": [JOB],
    "/api/v1/jobs/1": {**JOB, "match_details": {"band": "excellent", "explanation": "Good fit", "missing_required": []},
                       "eligibility_evidence": [], "eligibility_details": {"evidence_quote": "Remote (India)"},
                       "pipeline_transitions": [{"from_status": "ELIGIBLE", "to_status": "AWAITING_APPROVAL"}]},
    "/api/v1/applications": [{"id": 5, "company": "Example AI", "title": "AI Engineer", "channel": "official_application_url",
                              "status": "AWAITING_APPROVAL"}],
    "/api/v1/applications/5": {"id": 5, "channel": "official_application_url", "status": "AWAITING_APPROVAL",
                               "application_url": "https://jobs.ashbyhq.com/x/1", "cover_letter": "Dear team",
                               "answers": {}, "result": {}, "permission": {"allowed": False, "reasons": ["DRY_RUN"]},
                               "tailored_cv": {"version": 1, "truth_check": {"passed": True}, "changes": {},
                                               "material_change": False, "review_status": "pending"}},
    "/api/v1/company-research": [],
    "/api/v1/contacts": [], "/api/v1/contact-forms": [], "/api/v1/ats-boards": [],
    "/api/v1/sources/health": {"sources": [], "registry": {}, "not_implemented": {}},
    "/api/v1/tasks": [], "/api/v1/follow-ups": [],
    "/api/v1/decisions": {
        "counts": {"identity": 1, "eligibility": 1, "packets": 1, "missing_answers": 1, "awaiting_submission": 1,
                   "attempts": 1},
        "sections": {
            "identity": [{"kind": "employer_identity", "company": "Example AI", "company_key": "exampleai",
                          "jobs": [{"job_id": 1, "title": "AI Engineer", "score": 88, "company": "Example AI"}],
                          "claimed_domains": ["example.ai"], "candidate_urls": ["https://example.ai"],
                          "reasons": ["The employer's identity is not independently verified."],
                          "identity": {"status": "unverified"}, "other_blockers": [], "note": "Check it."}],
            "eligibility": [{"kind": "eligibility_review", "job_id": 1, "title": "AI Engineer", "company": "Example AI",
                             "score": 88, "eligibility_status": "UNKNOWN_REQUIRES_REVIEW",
                             "eligibility_confidence": 0.4, "eligibility_reason": "No India statement.",
                             "eligibility_evidence": [], "india_check": {}, "reasons": ["India unknown"],
                             "application_url": "https://jobs.ashbyhq.com/x/1", "note": "Never marked by hand."}],
            "packets": [{"kind": "packet_review", "application_id": 5, "job_id": 1, "channel": "official_application_url",
                         "status": "AWAITING_APPROVAL", "company": "Example AI", "title": "AI Engineer",
                         "blocking_questions": [{"field": "question_1", "label": "Notice period?", "status": "missing"}]}],
            "missing_answers": [{"kind": "missing_answers", "application_id": 5, "job_id": 1,
                                 "channel": "official_application_url", "status": "AWAITING_APPROVAL",
                                 "company": "Example AI", "title": "AI Engineer",
                                 "blocking_questions": [{"field": "question_1", "label": "Notice period?",
                                                         "status": "missing"}]}],
            "awaiting_submission": [{"kind": "awaiting_submission", "application_id": 6, "company": "Example AI",
                                     "title": "AI Engineer", "note": "Approved."}],
            "attempts": [{"kind": "application_attempt", "application_id": 7, "company": "Example AI",
                          "title": "AI Engineer", "note": "It may have been submitted.",
                          "attempt": {"attempt": 1, "state": "uncertain", "handed_off_at": "2026-12-07T10:00:00+00:00",
                                      "outcome": "no_confirmation", "evidence": {}, "vacancy_evidence": {},
                                      "events": []}}],
        },
        "verified_employers": [],
    },
    "/api/v1/funnel": {"counts": {"discovered": 10, "duplicate": 1, "strong_match": 2}, "note": "Overlapping.",
                       "detail": {"top_blocked_reasons": [["India work eligibility is not explicitly confirmed.", 4]]},
                       "decisions": {}},
}


TOKEN = "jhs_dashboard-test-session"


def test_dashboard_renders_metrics_filters_warnings_and_packet(monkeypatch):
    seen_headers = []

    def fake_get(url, params=None, timeout=None, headers=None):
        seen_headers.append(headers or {})
        path = "/" + url.split("/", 3)[3]
        request = httpx.Request("GET", url)
        return httpx.Response(200, json=RESPONSES[path], request=request)

    def fake_post(*_args, **_kwargs):
        raise AssertionError("Rendering the dashboard must not trigger any POST")

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "post", fake_post)
    app = streamlit_testing.AppTest.from_file(str(DASHBOARD), default_timeout=30)
    app.session_state["api_token"] = TOKEN
    app.run()
    assert not app.exception, app.exception
    # Every API call carries the owner session token; none goes unauthenticated.
    assert seen_headers and all(headers.get("Authorization") == f"Bearer {TOKEN}" for headers in seen_headers)
    labels = {metric.label for metric in app.metric}
    for label in ("India eligible", "Contractor eligible", "EOR eligible", "Awaiting approval", "Emails sent",
                  "Daily quota", "CVs tailored", "Interviews", "Offers"):
        assert label in labels
    warnings = " ".join(item.value for item in app.warning)
    assert "overdue" in warnings and "remoteok" in warnings
    select_labels = {box.label for box in app.selectbox}
    for label in ("Eligibility", "Application status", "Remote arrangement", "Seniority", "Funding stage", "Source"):
        assert label in select_labels


def test_dashboard_asks_for_login_and_calls_nothing_without_a_session(monkeypatch):
    def no_call(*_args, **_kwargs):
        raise AssertionError("No API call may be made before sign-in")

    monkeypatch.setattr(httpx, "get", no_call)
    monkeypatch.setattr(httpx, "post", no_call)
    app = streamlit_testing.AppTest.from_file(str(DASHBOARD), default_timeout=30)
    app.run()
    assert not app.exception, app.exception
    assert any(field.label == "Owner password" for field in app.text_input)
    assert not app.metric


def test_dashboard_signs_in_and_drops_an_expired_session(monkeypatch):
    logins = []

    def fake_post(url, json=None, timeout=None, **_kwargs):
        logins.append(url)
        assert url.endswith("/api/v1/auth/login") and json == {"password": "the owner password"}
        return httpx.Response(200, json={"token": TOKEN}, request=httpx.Request("POST", url))

    def expired_get(url, params=None, timeout=None, headers=None):
        assert headers == {"Authorization": f"Bearer {TOKEN}"}
        return httpx.Response(401, json={"detail": "expired"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", expired_get)
    app = streamlit_testing.AppTest.from_file(str(DASHBOARD), default_timeout=30)
    app.run()
    app.text_input[0].input("the owner password")
    app.button[0].click()
    app.run()
    assert not app.exception, app.exception
    assert logins and "api_token" not in app.session_state  # the 401 discarded the token
    assert any("expired" in item.value for item in app.warning)


def _fake_get(url, params=None, timeout=None, headers=None):
    path = "/" + url.split("/", 3)[3]
    return httpx.Response(200, json=RESPONSES[path], request=httpx.Request("GET", url))


def test_decision_queue_renders_and_owner_controls_use_the_owner_session(monkeypatch):
    posts = []

    def fake_post(url, json=None, params=None, headers=None, timeout=None):
        posts.append((url.split("/api/v1", 1)[1], json, headers))
        return httpx.Response(200, json={"resolved": True}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "get", _fake_get)
    monkeypatch.setattr(httpx, "post", fake_post)
    app = streamlit_testing.AppTest.from_file(str(DASHBOARD), default_timeout=30)
    app.session_state["api_token"] = TOKEN
    app.run()
    assert not app.exception, app.exception
    labels = {metric.label for metric in app.metric}
    for label in ("Employer identity", "Eligibility review", "Packets to review", "Missing answers",
                  "Awaiting submission", "Failed / uncertain attempts", "Unverified employer", "Strong matches"):
        assert label in labels
    assert posts == []  # rendering never acts
    # Confirming an employer stays disabled until the owner ticks their own confirmation.
    confirm = next(button for button in app.button if button.label == "Confirm identity and re-check these jobs")
    assert confirm.disabled
    # Approval stays disabled while a required employer question is unanswered.
    approve = next(button for button in app.button if button.key == "queue_approve_5")
    assert approve.disabled
    next(button for button in app.button if button.label == "I submitted it").click()
    app.run()
    assert not app.exception, app.exception
    path, body, headers = posts[0]
    assert path == "/applications/7/attempts/resolve" and body["outcome"] == "submitted"
    assert headers == {"Authorization": f"Bearer {TOKEN}"}
