"""CV PDF readability for applicant-tracking systems (ATS)."""

from __future__ import annotations

import asyncio
import copy
import sys
from pathlib import Path

import pytest

from job_hunter.agents.resume_tailoring import ResumeTailoringAgent
from job_hunter.config import Settings
from job_hunter.cv_readability import check_cv_pdf, fold, non_ascii_date_ranges
from job_hunter.cv_tailor import (
    ats_dates,
    render_pdf,
    tailor_cv,
    verify_tailored_cv,
    write_tailored_cv,
)
from job_hunter.schemas import AgentTaskMessage

sys.path.insert(0, str(Path(__file__).parent))
from test_tailoring_and_writing import JOB, PROFILE  # noqa: E402

pytest.importorskip("fpdf")
pytest.importorskip("pypdf")


def test_rendered_cv_passes_and_dates_use_ascii_hyphens(tmp_path: Path):
    cv = tailor_cv(PROFILE, JOB)
    result = check_cv_pdf(write_tailored_cv(cv, tmp_path, "cv")["pdf_path"], cv)
    assert result["status"] == "pass" and result["extractor"] == "pypdf"
    assert result["pages"] == 1 and result["checked"] > 10
    assert result["missing"] == [] and result["warnings"] == []
    # Display only: the CV's own dates (compared by the truth check) are unchanged.
    assert verify_tailored_cv(cv, PROFILE)["passed"]


def test_missing_bullet_name_and_phone_are_reported(tmp_path: Path):
    cv = tailor_cv(PROFILE, JOB)
    pdf = render_pdf(cv, tmp_path / "cv.pdf")
    claimed = copy.deepcopy(cv)
    claimed.experience[0]["bullets"].append("Led a team of forty engineers across three continents.")
    claimed.header = {**claimed.header, "full_name": "Somebody Else", "phone": "+91 99999 11111"}
    result = check_cv_pdf(pdf, claimed)
    assert result["status"] == "fail"
    assert result["missing"][0] == "phone"
    assert any(item.startswith("full_name") for item in result["missing"])
    assert any("forty engineers" in item for item in result["missing"])


def test_page_limit_and_missing_pdf(tmp_path: Path):
    cv = tailor_cv(PROFILE, JOB)
    pdf = render_pdf(cv, tmp_path / "cv.pdf")
    assert check_cv_pdf(pdf, cv, max_pages=0)["status"] == "fail"
    assert check_cv_pdf(tmp_path / "absent.pdf", cv)["status"] == "unavailable"
    assert check_cv_pdf(None, cv)["status"] == "unavailable"


def test_a_pdf_without_a_text_layer_fails(tmp_path: Path):
    from fpdf import FPDF

    pdf = FPDF()
    pdf.add_page()
    pdf.rect(10, 10, 50, 50)  # drawing only, like a scanned image: no extractable text
    path = tmp_path / "image_only.pdf"
    pdf.output(str(path))
    result = check_cv_pdf(path, tailor_cv(PROFILE, JOB))
    assert result["status"] == "fail" and result["problems"]


def test_fold_and_date_helpers():
    assert fold("Built “RAG” – 35–40%") == fold('Built "RAG" - 35-40%')
    assert non_ascii_date_ranges("AI Engineer | 2025 – Present\nOther 2019-2021") == ["AI Engineer | 2025 – Present"]
    assert non_ascii_date_ranges("Improved recall 35–40%") == []
    assert ats_dates("Jan 2024 — Present") == "Jan 2024 - Present"
    assert ats_dates("Mar 2023 – Aug 2023") == "Mar 2023 - Aug 2023"
    assert ats_dates("B.Tech – CS | 2018 – 2022") == "B.Tech – CS | 2018 - 2022"
    for untouched in ("35–40%", "AI – NLP", "1200–1500 users"):
        assert ats_dates(untouched) == untouched


def test_tailoring_agent_records_readability(tmp_path: Path, monkeypatch):
    settings = Settings(_env_file=None, private_data_dir=tmp_path)
    monkeypatch.setattr("job_hunter.agents.resume_tailoring.get_settings", lambda: settings)
    message = AgentTaskMessage(target_agent="ResumeTailoringAgent", task_type="tailor",
                               payload={"job": {**JOB, "id": 7}, "profile": PROFILE, "write_files": True})
    outcome = asyncio.run(ResumeTailoringAgent().execute(message))
    assert outcome.data["ats_readability"]["status"] == "pass"
    assert outcome.data["truth_check"]["ats_readability"]["status"] == "pass"
    assert outcome.data["truth_check"]["passed"]
