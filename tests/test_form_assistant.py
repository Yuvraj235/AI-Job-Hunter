"""Employer-form assistant tests. Only local fixture pages are used; nothing is sent out."""

from __future__ import annotations

import asyncio
import json
import stat
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from job_hunter.ats_adapters import build_ats_form
from job_hunter.browser.form_assistant import (
    FormAssistant,
    FormInspection,
    InspectedField,
    LedgerRefused,
    plan_fill,
)
from job_hunter.config import Settings
from job_hunter.permissions import PermissionDecision, PermissionGuard

CANDIDATE = {
    "full_name": "Test Candidate",
    "email": "candidate@example.test",
    "phone": "+91 99999 00000",
    "location": "Noida, India",
    "links": {"github": "https://github.com/example-candidate"},
}

_FORM_FIELDS = """
<label for="first_name">First name</label><input id="first_name" name="first_name" required>
<label for="last_name">Last name</label><input id="last_name" name="last_name" required>
<label for="email">Email</label><input id="email" name="email" type="email" required>
<label for="phone">Phone</label><input id="phone" name="phone" type="tel">
<label for="linkedin">LinkedIn profile</label><input id="linkedin" name="linkedin">
<label for="resume">Resume/CV</label><input id="resume" name="resume" type="file" required>
<label for="cover">Cover letter</label><textarea id="cover" name="cover_letter"></textarea>
"""
_CLICK_THEN_THANKS = (
    "event.preventDefault(); window.__submitted = true; "
    "fetch('/clicked').then(() => { location.href = '/thank-you.html'; });"
)
_CLICK_ONLY = "event.preventDefault(); window.__submitted = true; fetch('/clicked');"


def _page(form_body: str, onsubmit: str = _CLICK_THEN_THANKS, extra: str = "") -> str:
    return f"""<!doctype html><html><head><title>Careers — Apply</title></head><body>
<h1>Apply for Machine Learning Engineer</h1><p>Join our team. Submit your application.</p>
<form id="application" onsubmit="{onsubmit}">{form_body}{extra}
<button type="submit" id="submit-btn">Submit application</button></form></body></html>"""


PAGES = {
    "careers-unresolved.html": _page(
        _FORM_FIELDS
        + """<label for="permit">Do you hold a valid work permit for Germany?</label>
<input id="permit" name="permit" required>
<label><input type="checkbox" name="privacy" required> I agree to the privacy policy</label>"""
    ),
    "careers-clean.html": _page(_FORM_FIELDS),
    "careers-unconfirmed.html": _page(_FORM_FIELDS, onsubmit=_CLICK_ONLY),
    "careers-captcha.html": _page(
        _FORM_FIELDS, extra='<div class="g-recaptcha" data-sitekey="test"></div>'
    ),
    "sales.html": """<!doctype html><html><body><h1>Talk to sales</h1>
<form onsubmit="event.preventDefault(); fetch('/clicked');">
<label for="n">Name</label><input id="n" name="name">
<label for="co">Company size</label><input id="co" name="company_size">
<label for="msg">Request a demo of our pricing plans</label><textarea id="msg" name="demo"></textarea>
<button type="submit">Request a demo</button></form></body></html>""",
    "thank-you.html": "<html><body><h1>Thank you</h1><p>Your application has been received.</p>"
    "</body></html>",
    "clicked": "ok",
    # A real POST form: in preview the browser must never send it, even if Submit is pressed.
    "careers-post.html": """<!doctype html><html><head><title>Careers - Apply</title></head><body>
<h1>Apply for Machine Learning Engineer</h1><p>Join our team. Submit your application.</p>
<form id="application" method="post" action="/apply">""" + _FORM_FIELDS + """
<button type="submit" id="submit-btn">Submit application</button></form></body></html>""",
    # Greenhouse-style hosted form: classic field names, a custom question, a choice question,
    # an optional demographic question and a required consent checkbox.
    "greenhouse.html": """<!doctype html><html><head><title>Apply - Example AI</title></head><body>
<h1>Apply for Junior AI Engineer at Example AI</h1><p>Submit your application.</p>
<form id="application_form" method="post" action="/apply">
<label for="first_name">First Name</label><input id="first_name" name="job_application[first_name]" required>
<label for="last_name">Last Name</label><input id="last_name" name="job_application[last_name]" required>
<label for="email">Email</label><input id="email" name="job_application[email]" type="email" required>
<label for="phone">Phone</label><input id="phone" name="job_application[phone]" type="tel">
<label for="resume">Resume/CV</label><input id="resume" name="job_application[resume]" type="file" required>
<input type="hidden" name="job_application[answers_attributes][0][question_id]" value="111">
<label for="q111">What is your notice period?</label>
<input id="q111" name="job_application[answers_attributes][0][text_value]" required>
<label for="q222">Will you now or in the future require visa sponsorship?</label>
<select id="q222" name="job_application[answers_attributes][1][boolean_value]" required>
<option value="">Select</option><option value="1">Yes</option><option value="0">No</option></select>
<label for="gender">Gender</label>
<select id="gender" name="job_application[gender]"><option value="">Select</option><option>Male</option>
<option>Female</option><option>Decline to self identify</option></select>
<label><input type="checkbox" id="consent" name="consent" required> I consent to the privacy policy</label>
EXTRA
<button type="submit" id="submit_app">Submit Application</button></form></body></html>""",
}
PAGES["greenhouse-unknown.html"] = PAGES["greenhouse.html"].replace(
    "EXTRA", '<label for="q333">Describe your favourite paper</label><textarea id="q333" name="q333" required></textarea>'
)
PAGES["greenhouse.html"] = PAGES["greenhouse.html"].replace("EXTRA", "")

GREENHOUSE_QUESTIONS = [
    {"name": "first_name", "label": "First Name", "type": "input_text", "required": True, "group": "questions"},
    {"name": "last_name", "label": "Last Name", "type": "input_text", "required": True, "group": "questions"},
    {"name": "email", "label": "Email", "type": "input_text", "required": True, "group": "questions"},
    {"name": "phone", "label": "Phone", "type": "input_text", "required": False, "group": "questions"},
    {"name": "resume", "label": "Resume/CV", "type": "input_file", "required": True, "group": "questions"},
    {"name": "question_111", "label": "What is your notice period?", "type": "input_text", "required": True,
     "group": "questions"},
    {"name": "question_222", "label": "Will you now or in the future require visa sponsorship?",
     "type": "multi_value_single_select", "required": True, "options": ["Yes", "No"], "group": "questions"},
    {"name": "gender", "label": "Gender", "type": "multi_value_single_select", "required": False,
     "options": ["Male", "Female", "Decline to self identify"], "group": "compliance"},
]
GREENHOUSE_PROFILE = {
    "full_name": "Test Candidate", "email": "candidate@example.test", "phone": "+91 99999 00000",
    "field_provenance": {"full_name": "cv", "email": "cv", "phone": "cv"},
    "candidate_policy": {"physical_base_country": "India", "relocation_enabled": False},
}


class _Server:
    def __init__(self, root: Path):
        self.requests: list[str] = []
        server_ref = self

        class Handler(SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(root), **kwargs)

            def do_GET(self):  # noqa: N802
                server_ref.requests.append(self.path)
                super().do_GET()

            def do_POST(self):  # noqa: N802
                server_ref.requests.append(f"POST {self.path}")
                self.send_response(303)
                self.send_header("Location", "/thank-you.html")
                self.end_headers()

            def log_message(self, *_args):
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture(scope="module")
def chromium_available():
    pytest.importorskip("playwright")

    async def probe() -> None:
        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            await browser.close()

    try:
        asyncio.run(probe())
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Chromium cannot launch here: {type(exc).__name__}")


@pytest.fixture
def site(tmp_path: Path):
    root = tmp_path / "site"
    root.mkdir()
    for name, body in PAGES.items():
        (root / name).write_text(body, encoding="utf-8")
    server = _Server(root)
    yield server
    server.close()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        private_data_dir=tmp_path / "private",
        dry_run=True,
        form_assist_headless=True,
    )


@pytest.fixture
def packet(tmp_path: Path) -> dict:
    cv = tmp_path / "tailored_cv.pdf"
    cv.write_bytes(b"%PDF-1.4\n% test cv\n")
    return {"cover_letter": "I would like to apply.", "cv_path": str(cv), "answers": {}}


class AllowAllGuard(PermissionGuard):
    """Test-only guard that permits everything, to exercise the confirmation logic."""

    def check(self, action, **_kwargs):  # type: ignore[override]
        return PermissionDecision(action=action, allowed=True, reasons=[])


def _inspection(*fields: InspectedField) -> FormInspection:
    return FormInspection(
        url="https://careers.example/apply",
        final_url="https://careers.example/apply",
        fields=list(fields),
        file_inputs=[item.selector for item in fields if item.type == "file"],
        purpose="recruitment",
        appropriate_for_recruitment=True,
    )


# ------------------------------------------------------------- pure planning


def test_plan_fill_uses_only_verified_values_and_flags_unknown_required():
    inspection = _inspection(
        InspectedField("first_name", "First name", "text", True, "#first_name"),
        InspectedField("last_name", "Last name", "text", True, "#last_name"),
        InspectedField("email", "Email", "email", True, "#email"),
        InspectedField("linkedin", "LinkedIn profile", "text", False, "#linkedin"),
        InspectedField("website", "Portfolio", "url", True, "#website"),
        InspectedField("resume", "Resume", "file", True, "#resume"),
        InspectedField("permit", "Do you hold a work permit for Germany?", "text", True, "#permit"),
        InspectedField("salary", "Expected salary", "text", True, "#salary"),
        InspectedField("pwd", "Password", "password", True, "#pwd"),
        InspectedField("otp", "Verification code", "text", True, "#otp"),
        InspectedField("terms", "I agree to the terms", "checkbox", True, "#terms"),
        InspectedField("cover", "Cover letter", "textarea", False, "#cover"),
    )
    plan = plan_fill(
        inspection,
        CANDIDATE,
        {"cover_letter": "Hello team", "cv_path": "/private/cv.pdf", "answers": {}},
    )
    values = {
        entry["field_label"]: entry.get("value", entry.get("file_path")) for entry in plan.entries
    }
    assert values["First name"] == "Test"
    assert values["Last name"] == "Candidate"
    assert values["Email"] == CANDIDATE["email"]
    assert values["Resume"] == "/private/cv.pdf"
    assert values["Cover letter"] == "Hello team"
    # LinkedIn and portfolio are absent from the profile, so they are never filled.
    assert "LinkedIn profile" not in values and "Portfolio" not in values
    for label in (
        "Portfolio",
        "Do you hold a work permit for Germany?",
        "Expected salary",
        "Password",
        "Verification code",
        "I agree to the terms",
    ):
        assert label in plan.unresolved_required
    assert all(entry["field_type"] not in {"password", "checkbox"} for entry in plan.entries)


def test_plan_fill_uses_prepared_answers_and_valid_select_options():
    inspection = _inspection(
        InspectedField(
            "auth",
            "Are you legally able to work from India?",
            "select",
            True,
            "#auth",
            ["Select", "Yes", "No"],
        ),
        InspectedField("country", "Country", "select", True, "#country", ["Germany", "India"]),
        InspectedField("notice", "Notice period", "text", True, "#notice"),
    )
    plan = plan_fill(
        inspection,
        CANDIDATE,
        {
            "answers": {
                "Are you legally able to work from India?": "Yes",
                "notice period": "Immediately",
            }
        },
    )
    values = {entry["field_label"]: entry["value"] for entry in plan.entries}
    assert values == {
        "Are you legally able to work from India?": "Yes",
        "Country": "India",
        "Notice period": "Immediately",
    }
    assert plan.unresolved_required == []


def test_application_prefill_uses_the_approved_answer_snapshot_not_a_changed_profile():
    inspection = _inspection(
        InspectedField("first_name", "First name", "text", True, "#first_name"),
        InspectedField("email", "Email", "email", True, "#email"),
        InspectedField("phone", "Phone", "tel", True, "#phone"),
        InspectedField("location", "Current location", "text", True, "#location"),
        InspectedField("linkedin", "LinkedIn profile", "url", False, "#linkedin"),
    )
    plan = plan_fill(
        inspection,
        {
            "full_name": "Changed Candidate",
            "email": "changed@example.test",
            "phone": "+91 00000 00000",
            "location": "Mumbai, India",
            "links": {"linkedin": "https://linkedin.com/in/changed"},
        },
        {
            "freeze_candidate": True,
            "candidate_snapshot": {
                "full_name": "Approved Candidate",
                "email": "approved@example.test",
                "phone": "+91 99999 00000",
                "location": "Noida, India",
                "links": {"linkedin": "https://linkedin.com/in/approved"},
            },
        },
    )

    values = {entry["field_label"]: entry["value"] for entry in plan.entries}
    assert values == {
        "First name": "Approved",
        "Email": "approved@example.test",
        "Phone": "+91 99999 00000",
        "Current location": "Noida, India",
        "LinkedIn profile": "https://linkedin.com/in/approved",
    }


def test_url_safety_blocks_restricted_platforms_and_local_hosts(settings):
    assistant = FormAssistant(settings)
    assert assistant.url_block_reasons("https://www.linkedin.com/jobs/view/1")
    assert assistant.url_block_reasons("https://in.indeed.com/viewjob?jk=1")
    assert assistant.url_block_reasons("ftp://careers.example/apply")
    assert assistant.url_block_reasons("http://127.0.0.1:8000/apply")
    assert assistant.url_block_reasons("file:///tmp/form.html")
    local = FormAssistant(settings, allow_local_test_hosts=True)
    assert local.url_block_reasons("http://127.0.0.1:8000/apply") == []
    assert local.url_block_reasons("https://www.linkedin.com/jobs/view/1")


class FakeLedger:
    """Stands in for the API attempt ledger; records the order of every step."""

    def __init__(self, calls: list | None = None, refuse_reserve: list[str] | None = None,
                 refuse_handoff: list[str] | None = None):
        self.calls = calls if calls is not None else []
        self.refuse_reserve = refuse_reserve
        self.refuse_handoff = refuse_handoff

    def reserve(self, content_hash):
        self.calls.append(("reserve", content_hash))
        if self.refuse_reserve:
            raise LedgerRefused(self.refuse_reserve)
        return {"id": 1, "reservation_token": "tok-123456"}

    def handoff(self, token, content_hash):
        self.calls.append(("handoff", token))
        if self.refuse_handoff:
            raise LedgerRefused(self.refuse_handoff)
        return {"state": "handed_off"}

    def release(self, token, reason):
        self.calls.append(("release", reason))

    def outcome(self, token, *, confirmation_detected, evidence):
        self.calls.append(("outcome", confirmation_detected, evidence.get("final_url", "")))
        return {}


async def _no_owner(_page) -> None:
    return None


async def _owner_clicks_submit(page) -> None:
    async with page.expect_navigation(timeout=10_000):
        await page.click("#submit-btn")


async def test_linkedin_is_blocked_without_launching_a_browser(settings, tmp_path, monkeypatch):
    async def never_launch(self):
        raise AssertionError("browser must not be launched")

    monkeypatch.setattr(FormAssistant, "_launch", never_launch)
    for mode in ("preview", "assist"):
        ledger = FakeLedger()
        result = await FormAssistant(settings, allow_local_test_hosts=True).run(
            "https://www.linkedin.com/jobs/view/123", CANDIDATE, {}, kind="application", entity_id=1,
            content_hash="x", evidence_dir=tmp_path / "evidence", mode=mode, ledger=ledger, owner_action=_no_owner,
        )
        assert result.status == "blocked"
        assert result.submitted is False
        assert "LinkedIn" in result.blocked_reasons[0]
        assert ledger.calls == []  # nothing was reserved


async def test_assist_mode_refuses_contact_forms_and_headless_runs(settings, tmp_path):
    contact = await _assistant(settings).run(
        "http://127.0.0.1:9/contact", CANDIDATE, {}, kind="contact_form", entity_id=1, content_hash="x",
        evidence_dir=tmp_path, mode="assist", ledger=FakeLedger(), owner_action=_no_owner,
    )
    assert contact.status == "blocked" and "contact forms are never submitted" in contact.blocked_reasons[0]
    headless = await _assistant(settings).run(
        "http://127.0.0.1:9/apply", CANDIDATE, {}, kind="application", entity_id=1, content_hash="x",
        evidence_dir=tmp_path, mode="assist", ledger=FakeLedger(),
    )
    assert headless.status == "blocked" and "visible browser" in headless.blocked_reasons[0]
    no_ledger = await _assistant(settings).run(
        "http://127.0.0.1:9/apply", CANDIDATE, {}, kind="application", entity_id=1, content_hash="x",
        evidence_dir=tmp_path, mode="assist", owner_action=_no_owner,
    )
    assert no_ledger.status == "blocked" and "ledger" in no_ledger.blocked_reasons[0]


# ------------------------------------------------------------- browser tests


def _assistant(settings, guard=None) -> FormAssistant:
    return FormAssistant(settings, guard, allow_local_test_hosts=True, headless=True)


async def test_inspect_finds_fields_selectors_and_purpose(chromium_available, site, settings):
    inspection = await _assistant(settings).inspect(f"{site.base}/careers-unresolved.html")
    labels = {item.label: item for item in inspection.fields}
    assert inspection.purpose == "recruitment"
    assert inspection.appropriate_for_recruitment is True
    assert labels["Email"].selector == '[id="email"]'
    assert inspection.file_inputs == ['[id="resume"]']
    assert inspection.submit_selectors == ['[id="submit-btn"]']
    assert inspection.captcha_detected is False


async def test_dry_run_prefills_with_unresolved_question(
    chromium_available, site, settings, packet, tmp_path
):
    evidence = tmp_path / "evidence"
    result = await _assistant(settings).run(
        f"{site.base}/careers-unresolved.html",
        CANDIDATE,
        packet,
        kind="application",
        entity_id=7,
        content_hash="abc",
        evidence_dir=evidence,
    )
    assert result.status == "manual_action_required"
    assert result.submitted is False
    assert "Do you hold a valid work permit for Germany?" in result.unresolved_required
    assert "I agree to the privacy policy" in result.unresolved_required
    assert "I agree to the privacy policy" in result.owner_fields  # never ticked automatically
    assert "LinkedIn profile" not in result.filled
    assert {"First name", "Email", "Cover letter"} <= set(result.filled)
    assert "Resume/CV" not in result.filled
    assert result.deferred_uploads == ["Resume/CV"]
    assert any("upload deferred" in note for note in result.notes)
    screenshot = Path(result.screenshot_path)
    assert screenshot.is_file()
    assert stat.S_IMODE(screenshot.stat().st_mode) == 0o600
    assert stat.S_IMODE(evidence.stat().st_mode) == 0o700
    sidecar = json.loads(Path(result.sidecar_path).read_text())
    serialized = json.dumps(sidecar)
    assert CANDIDATE["email"] not in serialized and CANDIDATE["phone"] not in serialized
    assert "/clicked" not in site.requests


async def test_clean_form_preview_is_ready_for_an_assisted_attempt_without_upload(
    chromium_available, site, settings, packet, tmp_path
):
    result = await _assistant(settings).run(
        f"{site.base}/careers-clean.html",
        CANDIDATE,
        packet,
        kind="application",
        entity_id=8,
        content_hash="abc",
        evidence_dir=tmp_path / "evidence",
    )
    assert result.status == "prefilled_awaiting_approval"
    assert result.submitted is False and result.handed_off is False
    assert result.unresolved_required == []
    assert result.deferred_uploads == ["Resume/CV"] and "Resume/CV" not in result.filled
    assert "/clicked" not in site.requests


async def test_preview_blocks_every_submission_even_if_submit_is_pressed(
    chromium_available, site, settings, packet, tmp_path
):
    async def owner_presses_submit(page) -> None:
        # The submit button is disabled in preview; force a submission from the page itself.
        assert await page.locator("#submit-btn").is_disabled()
        await page.evaluate("document.getElementById('application').submit()")
        await page.wait_for_timeout(500)

    result = await _assistant(settings).run(
        f"{site.base}/careers-post.html", CANDIDATE, packet, kind="application", entity_id=15,
        content_hash="abc", evidence_dir=tmp_path / "evidence", owner_action=owner_presses_submit,
    )
    assert result.status == "prefilled_awaiting_approval"
    assert result.blocked_requests == ["POST /apply"]
    assert not any(request.startswith("POST") for request in site.requests)


async def test_emergency_stop_blocks_form_prefill_before_candidate_data_is_filled(
    chromium_available, site, settings, packet, tmp_path
):
    stopped = Settings(
        _env_file=None,
        private_data_dir=settings.private_data_dir,
        dry_run=True,
        emergency_stop=True,
        form_assist_headless=True,
    )
    ledger = FakeLedger()
    result = await _assistant(stopped).run(
        f"{site.base}/careers-clean.html",
        CANDIDATE,
        packet,
        kind="application",
        entity_id=14,
        content_hash="abc",
        evidence_dir=tmp_path / "evidence",
        mode="assist",
        ledger=ledger,
        owner_action=_no_owner,
    )
    assert result.status == "blocked"
    assert result.filled == []
    assert "Emergency stop is active." in result.blocked_reasons
    assert ledger.calls == []


async def test_assist_is_refused_by_the_ledger_with_safe_defaults(
    chromium_available, site, settings, packet, tmp_path
):
    ledger = FakeLedger(refuse_reserve=["DRY_RUN is true; nothing may be transmitted.",
                                        "ASSISTED_SUBMIT_ENABLED is false."])
    result = await _assistant(settings).run(
        f"{site.base}/careers-clean.html", CANDIDATE, packet, kind="application", entity_id=9,
        content_hash="abc", evidence_dir=tmp_path / "evidence", mode="assist", ledger=ledger,
        owner_action=_owner_clicks_submit,
    )
    assert result.status == "blocked"
    assert any("DRY_RUN" in reason for reason in result.blocked_reasons)
    assert result.filled == [] and result.handed_off is False
    assert ledger.calls == [("reserve", "abc")]
    assert site.requests == []  # the page was never even opened


async def test_captcha_stops_for_a_human_and_releases_the_reservation(
    chromium_available, site, settings, packet, tmp_path
):
    ledger = FakeLedger()
    result = await _assistant(settings).run(
        f"{site.base}/careers-captcha.html", CANDIDATE, packet, kind="application", entity_id=10,
        content_hash="abc", evidence_dir=tmp_path / "evidence", mode="assist", ledger=ledger,
        owner_action=_owner_clicks_submit,
    )
    assert result.status == "manual_action_required"
    assert result.captcha_detected is True
    assert result.submitted is False and result.handed_off is False
    assert result.manual_completion_url.endswith("/careers-captcha.html")
    assert [call[0] for call in ledger.calls] == ["reserve", "release"]
    assert "/clicked" not in site.requests


async def test_sales_form_is_never_used_for_recruitment(
    chromium_available, site, settings, packet, tmp_path
):
    result = await _assistant(settings, AllowAllGuard(settings)).run(
        f"{site.base}/sales.html",
        CANDIDATE,
        packet,
        kind="contact_form",
        entity_id=11,
        content_hash="abc",
        evidence_dir=tmp_path / "evidence",
    )
    assert result.status == "blocked"
    assert result.purpose == "sales"
    assert result.filled == []
    assert "/clicked" not in site.requests


async def test_assist_hands_off_before_the_cv_upload_and_never_clicks_submit(
    chromium_available, site, settings, packet, tmp_path, monkeypatch
):
    calls: list = []
    original_apply = FormAssistant._apply

    async def recording_apply(page, entry, errors):
        calls.append(("apply", entry["action"], entry["field_label"]))
        return await original_apply(page, entry, errors)

    monkeypatch.setattr(FormAssistant, "_apply", staticmethod(recording_apply))
    ledger = FakeLedger(calls)
    result = await _assistant(settings).run(
        f"{site.base}/careers-clean.html", CANDIDATE, packet, kind="application", entity_id=12,
        content_hash="abc", evidence_dir=tmp_path / "evidence", mode="assist", ledger=ledger,
        owner_action=_no_owner,
    )
    kinds = [call[0] if call[0] != "apply" else f"apply:{call[1]}" for call in calls]
    assert kinds.index("handoff") < kinds.index("apply:upload")  # the point of no return comes first
    assert kinds.index("apply:fill") < kinds.index("handoff")  # verified fields are filled before it
    assert result.handed_off is True and "Resume/CV" in result.filled
    # The owner did nothing: no confirmation, the outcome is unknown, the assistant never clicked.
    assert result.status == "owner_outcome_unknown"
    assert result.submitted is False
    assert calls[-1][0] == "outcome" and calls[-1][1] is False
    assert "/clicked" not in site.requests


async def test_assist_captures_the_confirmation_only_after_the_owner_submits(
    chromium_available, site, settings, packet, tmp_path
):
    ledger = FakeLedger()
    confirmed = await _assistant(settings).run(
        f"{site.base}/careers-clean.html", CANDIDATE, packet, kind="application", entity_id=13,
        content_hash="abc", evidence_dir=tmp_path / "evidence", mode="assist", ledger=ledger,
        owner_action=_owner_clicks_submit,
    )
    assert confirmed.status == "owner_confirmation_detected"
    assert confirmed.submitted is False  # the owner submitted; the assistant never records it as its own
    assert "thank" in confirmed.final_url
    assert Path(confirmed.post_submit_screenshot_path).is_file()
    assert ledger.calls[-1][0] == "outcome" and ledger.calls[-1][1] is True
    assert "/clicked" in site.requests

    async def owner_clicks_without_confirmation(page) -> None:
        await page.click("#submit-btn")
        await page.wait_for_timeout(300)

    unconfirmed_ledger = FakeLedger()
    unconfirmed = await _assistant(settings).run(
        f"{site.base}/careers-unconfirmed.html", CANDIDATE, packet, kind="application", entity_id=16,
        content_hash="abc", evidence_dir=tmp_path / "evidence", mode="assist", ledger=unconfirmed_ledger,
        owner_action=owner_clicks_without_confirmation,
    )
    assert unconfirmed.status == "owner_outcome_unknown"
    assert unconfirmed.confirmation_evidence == ""
    assert unconfirmed_ledger.calls[-1][0] == "outcome" and unconfirmed_ledger.calls[-1][1] is False


async def test_refused_handoff_uploads_nothing(chromium_available, site, settings, packet, tmp_path):
    ledger = FakeLedger(refuse_handoff=["The packet changed after the reservation."])
    result = await _assistant(settings).run(
        f"{site.base}/careers-clean.html", CANDIDATE, packet, kind="application", entity_id=17,
        content_hash="abc", evidence_dir=tmp_path / "evidence", mode="assist", ledger=ledger,
        owner_action=_owner_clicks_submit,
    )
    assert result.status == "blocked" and result.handed_off is False
    assert "Resume/CV" not in result.filled
    assert [call[0] for call in ledger.calls] == ["reserve", "handoff"]
    assert "/clicked" not in site.requests


# ------------------------------------------------------------- Greenhouse (local fixture)


def _greenhouse_packet(cv_path: str, owner_answers: dict[str, str] | None = None) -> dict:
    form = build_ats_form("https://boards.greenhouse.io/exampleai/jobs/4012345", GREENHOUSE_QUESTIONS,
                          GREENHOUSE_PROFILE, fetch_status="fetched", owner_answers=owner_answers or {},
                          has_approved_cv=True)
    return {"cover_letter": "", "cv_path": cv_path, "answers": {}, "ats_form": form}


async def test_greenhouse_form_is_filled_only_from_mapped_answers(
    chromium_available, site, settings, packet, tmp_path
):
    gh = _greenhouse_packet(packet["cv_path"], {"question_111": "30 days", "question_222": "No"})
    assert gh["ats_form"]["complete"] is True
    ledger = FakeLedger()
    seen: dict = {}

    async def owner_reviews(page) -> None:
        seen["notice"] = await page.input_value("#q111")
        seen["sponsorship"] = await page.locator("#q222 option:checked").inner_text()
        seen["gender"] = await page.input_value("#gender")
        seen["consent"] = await page.is_checked("#consent")
        seen["resume"] = await page.evaluate("document.getElementById('resume').files.length")

    result = await _assistant(settings).run(
        f"{site.base}/greenhouse.html", CANDIDATE, gh, kind="application", entity_id=20, content_hash="abc",
        evidence_dir=tmp_path / "evidence", mode="assist", ledger=ledger, owner_action=owner_reviews,
    )
    assert result.handed_off is True and result.status == "owner_outcome_unknown"
    assert seen == {"notice": "30 days", "sponsorship": "No", "gender": "", "consent": False, "resume": 1}
    assert result.owner_fields == ["I consent to the privacy policy"]  # left for the owner, not a stop
    assert not any(request.startswith("POST") for request in site.requests)


async def test_greenhouse_unanswered_or_unknown_questions_stop_before_the_handoff(
    chromium_available, site, settings, packet, tmp_path
):
    unanswered = _greenhouse_packet(packet["cv_path"])  # notice period and sponsorship are unanswered
    assert {item["field"] for item in unanswered["ats_form"]["blocking"]} == {"question_111", "question_222"}
    ledger = FakeLedger()
    result = await _assistant(settings).run(
        f"{site.base}/greenhouse.html", CANDIDATE, unanswered, kind="application", entity_id=21,
        content_hash="abc", evidence_dir=tmp_path / "evidence", mode="assist", ledger=ledger,
        owner_action=_no_owner,
    )
    assert result.status == "manual_action_required" and result.handed_off is False
    assert "What is your notice period?" in result.unresolved_required
    assert [call[0] for call in ledger.calls] == ["reserve", "release"]

    answered = _greenhouse_packet(packet["cv_path"], {"question_111": "30 days", "question_222": "No"})
    ledger = FakeLedger()
    unknown = await _assistant(settings).run(
        f"{site.base}/greenhouse-unknown.html", CANDIDATE, answered, kind="application", entity_id=22,
        content_hash="abc", evidence_dir=tmp_path / "evidence", mode="assist", ledger=ledger,
        owner_action=_no_owner,
    )
    assert unknown.status == "manual_action_required" and unknown.handed_off is False
    assert "Describe your favourite paper" in unknown.unresolved_required
    assert [call[0] for call in ledger.calls] == ["reserve", "release"]
