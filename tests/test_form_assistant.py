"""Employer-form assistant tests. Only local fixture pages are used; nothing is sent out."""

from __future__ import annotations

import asyncio
import json
import stat
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from job_hunter.browser.form_assistant import (
    FormAssistant,
    FormInspection,
    InspectedField,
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


async def test_linkedin_is_blocked_without_launching_a_browser(settings, tmp_path, monkeypatch):
    async def never_launch(self):
        raise AssertionError("browser must not be launched")

    monkeypatch.setattr(FormAssistant, "_launch", never_launch)
    result = await FormAssistant(settings, allow_local_test_hosts=True).run(
        "https://www.linkedin.com/jobs/view/123",
        CANDIDATE,
        {},
        kind="application",
        entity_id=1,
        content_hash="x",
        evidence_dir=tmp_path / "evidence",
        submit=True,
    )
    assert result.status == "blocked"
    assert result.submitted is False
    assert "LinkedIn" in result.blocked_reasons[0]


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
    assert "LinkedIn profile" not in result.filled
    assert {"First name", "Email", "Cover letter"} <= set(result.filled)
    assert "Resume/CV" not in result.filled
    assert "Resume/CV" in result.unresolved_required
    assert any("upload deferred" in note for note in result.notes)
    screenshot = Path(result.screenshot_path)
    assert screenshot.is_file()
    assert stat.S_IMODE(screenshot.stat().st_mode) == 0o600
    assert stat.S_IMODE(evidence.stat().st_mode) == 0o700
    sidecar = json.loads(Path(result.sidecar_path).read_text())
    serialized = json.dumps(sidecar)
    assert CANDIDATE["email"] not in serialized and CANDIDATE["phone"] not in serialized
    assert "/clicked" not in site.requests


async def test_clean_form_waits_for_approval_without_submit(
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
    assert result.status == "manual_action_required"
    assert result.submitted is False
    assert result.unresolved_required == ["Resume/CV"]
    assert "Resume/CV" not in result.filled
    assert "/clicked" not in site.requests


async def test_submit_is_blocked_by_permission_guard_by_default(
    chromium_available, site, settings, packet, tmp_path
):
    result = await _assistant(settings).run(
        f"{site.base}/careers-clean.html",
        CANDIDATE,
        packet,
        kind="application",
        entity_id=9,
        content_hash="abc",
        evidence_dir=tmp_path / "evidence",
        submit=True,
    )
    assert result.status == "blocked"
    assert result.submitted is False
    assert any("DRY_RUN" in reason for reason in result.blocked_reasons)
    assert result.filled == []
    assert "/clicked" not in site.requests  # the submit button was never clicked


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
    result = await _assistant(stopped).run(
        f"{site.base}/careers-clean.html",
        CANDIDATE,
        packet,
        kind="application",
        entity_id=14,
        content_hash="abc",
        evidence_dir=tmp_path / "evidence",
    )
    assert result.status == "blocked"
    assert result.filled == []
    assert "Emergency stop is active." in result.blocked_reasons


async def test_captcha_stops_for_a_human(chromium_available, site, settings, packet, tmp_path):
    result = await _assistant(settings, AllowAllGuard(settings)).run(
        f"{site.base}/careers-captcha.html",
        CANDIDATE,
        packet,
        kind="contact_form",
        entity_id=10,
        content_hash="abc",
        evidence_dir=tmp_path / "evidence",
        submit=True,
    )
    assert result.status == "manual_action_required"
    assert result.captcha_detected is True
    assert result.submitted is False
    assert result.manual_completion_url.endswith("/careers-captcha.html")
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
        submit=True,
    )
    assert result.status == "blocked"
    assert result.purpose == "sales"
    assert result.filled == []
    assert "/clicked" not in site.requests


async def test_permitted_submit_requires_confirmation_evidence(
    chromium_available, site, settings, packet, tmp_path
):
    assistant = _assistant(settings, AllowAllGuard(settings))
    confirmed = await assistant.run(
        f"{site.base}/careers-clean.html",
        CANDIDATE,
        packet,
        kind="application",
        entity_id=12,
        content_hash="abc",
        evidence_dir=tmp_path / "evidence",
        submit=True,
    )
    assert confirmed.status == "submitted_confirmed"
    assert confirmed.submitted is True
    assert "Resume/CV" in confirmed.filled
    assert "thank" in confirmed.final_url
    assert Path(confirmed.post_submit_screenshot_path).is_file()

    unconfirmed = await assistant.run(
        f"{site.base}/careers-unconfirmed.html",
        CANDIDATE,
        packet,
        kind="application",
        entity_id=13,
        content_hash="abc",
        evidence_dir=tmp_path / "evidence",
        submit=True,
    )
    assert unconfirmed.status == "submit_unconfirmed"
    assert unconfirmed.submitted is True
    assert unconfirmed.confirmation_evidence == ""
