import hashlib
from argparse import Namespace
from pathlib import Path

import pytest

from job_hunter.config import Settings
from scripts import form_assist


def _settings(monkeypatch, private_dir: Path) -> None:
    private_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        form_assist,
        "get_settings",
        lambda: Settings(_env_file=None, private_data_dir=private_dir),
    )


def test_form_assistant_refuses_to_substitute_original_resume_for_packet_cv(
    tmp_path, monkeypatch
):
    private_dir = tmp_path / "private"
    _settings(monkeypatch, private_dir)
    original = private_dir / "resumes" / "original.pdf"
    original.parent.mkdir()
    original.write_bytes(b"original resume")
    packet_bytes = b"approved tailored CV"
    application = {
        "tailored_cv": {
            "pdf_path": "tailored_cvs/job_1/cv.pdf",
            "attachment_format": "pdf",
            "attachment_sha256": hashlib.sha256(packet_bytes).hexdigest(),
        }
    }

    with pytest.raises(SystemExit, match="refusing to substitute"):
        form_assist._resolve_cv(Namespace(cv=None), application)


def test_form_assistant_only_accepts_the_approved_cv_bytes(tmp_path, monkeypatch):
    private_dir = tmp_path / "private"
    _settings(monkeypatch, private_dir)
    tailored = private_dir / "tailored_cvs" / "job_1" / "cv.pdf"
    tailored.parent.mkdir(parents=True)
    tailored.write_bytes(b"approved tailored CV")
    digest = hashlib.sha256(tailored.read_bytes()).hexdigest()
    application = {
        "tailored_cv": {
            "pdf_path": "tailored_cvs/job_1/cv.pdf",
            "attachment_format": "pdf",
            "attachment_sha256": digest,
        }
    }

    assert form_assist._resolve_cv(Namespace(cv=None), application) == str(tailored)
    assert form_assist._resolve_cv(Namespace(cv=str(tailored)), application) == str(
        tailored
    )

    tailored.write_bytes(b"changed after approval")
    with pytest.raises(SystemExit, match="does not match"):
        form_assist._resolve_cv(Namespace(cv=str(tailored)), application)


def test_form_assistant_does_not_select_an_original_resume_for_adhoc_forms(
    tmp_path, monkeypatch
):
    private_dir = tmp_path / "private"
    _settings(monkeypatch, private_dir)
    original = private_dir / "resumes" / "original.pdf"
    original.parent.mkdir()
    original.write_bytes(b"original resume")

    assert form_assist._resolve_cv(Namespace(cv=None), None) == ""


def test_form_assistant_sends_a_scoped_token_and_never_runs_without_one(tmp_path, monkeypatch):
    import httpx
    import pytest

    with pytest.raises(SystemExit, match="create-token"):
        form_assist.load_api_token(None, environ={})
    token_file = tmp_path / "form_assist.token"
    token_file.write_text("jht_secret-value\n")
    token_file.chmod(0o644)
    with pytest.raises(SystemExit, match="chmod 600") as refused:
        form_assist.load_api_token(str(token_file), environ={})
    assert "jht_secret-value" not in str(refused.value)
    token_file.chmod(0o600)
    assert form_assist.load_api_token(str(token_file), environ={}) == "jht_secret-value"
    assert form_assist.load_api_token(None, environ={"JOB_HUNTER_API_TOKEN": " jht_env "}) == "jht_env"

    seen = []

    def fake_get(url, headers=None, timeout=None):
        seen.append(headers)
        return httpx.Response(200, json={"id": 1}, request=httpx.Request("GET", url))

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.append(headers)
        status = 401 if url.endswith("/form-result") else 200
        return httpx.Response(status, json={"allowed": False, "reasons": ["DRY_RUN"]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(form_assist.httpx, "get", fake_get)
    monkeypatch.setattr(form_assist.httpx, "post", fake_post)
    monkeypatch.setitem(form_assist._TOKEN, "value", "jht_secret-value")
    assert form_assist._api_get("http://127.0.0.1:8000", "/api/v1/applications/1") == {"id": 1}
    decision = form_assist.RemotePermissionGuard("http://127.0.0.1:8000", 1).check("application_submit")
    assert decision.allowed is False
    form_assist._post_result("http://127.0.0.1:8000", 1, {"status": "prefilled"})
    assert seen == [{"Authorization": "Bearer jht_secret-value"}] * 3

    def unauthorized(url, headers=None, timeout=None):
        return httpx.Response(401, json={}, request=httpx.Request("GET", url))

    monkeypatch.setattr(form_assist.httpx, "get", unauthorized)
    with pytest.raises(SystemExit, match="rejected the credential"):
        form_assist._api_get("http://127.0.0.1:8000", "/api/v1/profile")
