"""Suite-wide safety nets.

* No test fetches employer application questions over the network. Packet preparation asks the
  ATS adapter for the posting's application questions
  (``job_hunter.orchestrator.fetch_application_questions``). Tests get "unavailable" unless they
  patch it themselves with local fixtures.
* No test writes a CV to the owner's real folder: ``TAILORED_CV_EXPORT_DIR`` points at a
  temporary folder before any settings object can be created, and every test gets its own.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

# Set before job_hunter is imported, so even settings cached at import time never see the
# owner's ~/Documents default.
_SESSION_EXPORT_DIR = Path(tempfile.mkdtemp(prefix="job-hunter-test-exports-"))
os.environ["TAILORED_CV_EXPORT_DIR"] = str(_SESSION_EXPORT_DIR)

import pytest  # noqa: E402

from job_hunter import orchestrator  # noqa: E402
from job_hunter.ats_adapters import QuestionFetch  # noqa: E402
from job_hunter.config import get_settings  # noqa: E402


@pytest.fixture(autouse=True)
def _no_network_application_questions(monkeypatch):
    async def unavailable(url: str) -> QuestionFetch:
        return QuestionFetch(status="unavailable", detail="Network disabled in tests.")

    monkeypatch.setattr(orchestrator, "fetch_application_questions", unavailable)


@pytest.fixture(autouse=True)
def _temporary_cv_export_dir(tmp_path_factory, monkeypatch):
    folder = tmp_path_factory.mktemp("visible-cvs")
    monkeypatch.setenv("TAILORED_CV_EXPORT_DIR", str(folder))
    get_settings.cache_clear()
    yield folder
    get_settings.cache_clear()


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_SESSION_EXPORT_DIR, ignore_errors=True)


@pytest.fixture()
def verifier_passes(monkeypatch):
    """For tests of the send and hand-off machinery itself: treat the mandatory independent
    verification as a fresh live pass. The gate's own refusals are tested in
    tests/test_verifier.py; never use this fixture there."""
    import job_hunter.verification as verification

    monkeypatch.setattr(verification, "require_fresh_verification", lambda *args, **kwargs: [])
