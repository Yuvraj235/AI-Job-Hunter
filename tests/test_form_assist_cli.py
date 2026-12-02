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
