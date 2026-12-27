"""Second reviewer: CV coverage, reorder-only revision, cover-letter review and verdicts."""

from __future__ import annotations

import asyncio
import copy
import sys
from pathlib import Path

from job_hunter.agents.application_review import ApplicationReviewAgent
from job_hunter.agents.resume_tailoring import ResumeTailoringAgent
from job_hunter.application_review import (
    build_tailored_cv,
    cv_coverage,
    review_application,
    review_cover_letter,
    reviewed_content_sha256,
    revise_for_coverage,
)
from job_hunter.config import Settings
from job_hunter.cv_tailor import tailor_cv, verify_tailored_cv
from job_hunter.schemas import AgentTaskMessage
from job_hunter.writing import compose_cover_letter

sys.path.insert(0, str(Path(__file__).parent))
from test_tailoring_and_writing import JOB, PROFILE  # noqa: E402

VECTOR_JOB = {"id": 9, "title": "Search Engineer", "company": "Acme",
              "description": "Vector search with FAISS. SQL a plus. Kubernetes in production."}


def _buried_cv():
    cv = tailor_cv(PROFILE, VECTOR_JOB)
    bullets = cv.experience[0]["bullets"]
    faiss = next(b for b in bullets if "FAISS" in b)
    cv.experience[0]["bullets"] = [b for b in bullets if b != faiss] + [faiss]
    cv.key_skills = [skill for skill in cv.key_skills if "FAISS" not in skill]
    return cv, faiss


def test_coverage_splits_prominent_buried_and_gaps():
    cv, _ = _buried_cv()
    coverage = cv_coverage(cv, VECTOR_JOB)
    assert "FAISS" in coverage["buried"]
    assert "Kubernetes" in coverage["gaps"] and "FAISS" not in coverage["gaps"]
    assert "SQL" in coverage["prominent"]


def test_revision_moves_existing_evidence_up_and_adds_nothing():
    cv, faiss = _buried_cv()
    revised, notes = revise_for_coverage(cv, PROFILE, VECTOR_JOB)
    assert notes and revised is not cv
    assert faiss in revised.experience[0]["bullets"][:2]
    assert any("FAISS" in skill for skill in revised.key_skills) or faiss in revised.experience[0]["bullets"][:2]
    assert sorted(revised.experience[0]["bullets"]) == sorted(cv.experience[0]["bullets"])
    assert [r["title"] for r in revised.experience] == [r["title"] for r in cv.experience]
    assert verify_tailored_cv(revised, PROFILE)["passed"]
    assert "Kubernetes" in cv_coverage(revised, VECTOR_JOB)["gaps"]  # a gap is never filled
    assert any(op.startswith("Reviewer:") for op in revised.changes["operations"])


def test_nothing_buried_means_no_revision():
    cv = tailor_cv(PROFILE, JOB)
    revised, notes = revise_for_coverage(cv, PROFILE, JOB)
    assert revised is cv and notes == []


def test_a_revision_that_fails_the_truth_check_is_discarded():
    cv, _ = _buried_cv()
    profile = copy.deepcopy(PROFILE)
    profile["summary"] = "A different summary."  # the CV no longer matches its source
    revised, notes = revise_for_coverage(cv, profile, VECTOR_JOB)
    assert revised is cv and notes == ["The reviewer's revision failed the truth check; the tailor's version was kept."]


def test_written_cv_hash_matches_the_dedup_hash(tmp_path: Path, monkeypatch):
    settings = Settings(_env_file=None, private_data_dir=tmp_path)
    monkeypatch.setattr("job_hunter.agents.resume_tailoring.get_settings", lambda: settings)
    message = AgentTaskMessage(target_agent="ResumeTailoringAgent", task_type="t",
                               payload={"job": VECTOR_JOB, "profile": PROFILE, "write_files": True})
    outcome = asyncio.run(ResumeTailoringAgent().execute(message))
    assert outcome.data["content_sha256"] == reviewed_content_sha256(PROFILE, VECTOR_JOB)
    assert outcome.data["review_revisions"] == build_tailored_cv(PROFILE, VECTOR_JOB)[1]


def test_cover_letter_review():
    letter = compose_cover_letter(PROFILE, {**JOB, "company": "Acme"}, {})
    clean = review_cover_letter(letter["text"], {**JOB, "company": "Acme"}, PROFILE, {}, letter["hook"])
    assert clean["issues"] == []
    assert any("generic" in warning for warning in clean["warnings"])  # no verified company quote
    other = review_cover_letter(letter["text"], {**JOB, "company": "Globex"}, PROFILE, {}, None)
    assert "The letter does not name the company." in other["issues"]
    padded = letter["text"] + "\nI am a team player passionate about AI and cut costs by 87%."
    flagged = review_cover_letter(padded, {**JOB, "company": "Acme"}, PROFILE, {}, None)
    assert any("87%" in issue for issue in flagged["issues"])
    assert any("team player" in warning for warning in flagged["warnings"])


def test_verdicts():
    job = {**JOB, "company": "Acme"}
    cv = tailor_cv(PROFILE, job)
    letter = compose_cover_letter(PROFILE, job, {})["text"]
    passing = review_application(cv=cv, profile=PROFILE, job=job, cover_letter=letter,
                                 hook={"quote": "q", "url": "https://acme.example"},
                                 ats_readability={"status": "pass", "warnings": [], "problems": []})
    assert passing["verdict"] in {"pass", "pass_with_notes"} and passing["issues"] == []
    failing_pdf = review_application(cv=cv, profile=PROFILE, job=job,
                                     ats_readability={"status": "fail", "problems": ["no text layer"]})
    assert failing_pdf["verdict"] == "hold" and failing_pdf["issues"] == ["ATS readability: no text layer"]


def test_agent_holds_when_written_files_differ_from_the_reviewed_cv():
    job = {**JOB, "company": "Acme"}
    packet = {"cover_letter": compose_cover_letter(PROFILE, job, {})["text"]}
    tailoring = {"files": {"pdf_path": "x.pdf"}, "content_sha256": "0" * 64,
                 "ats_readability": {"status": "pass", "warnings": [], "problems": []}}
    message = AgentTaskMessage(target_agent="ApplicationReviewAgent", task_type="review",
                               payload={"job": job, "profile": PROFILE, "tailoring": tailoring, "packet": packet})
    outcome = asyncio.run(ApplicationReviewAgent().execute(message))
    assert outcome.data["verdict"] == "hold"
    assert "CV: the written CV differs from the one the reviewer rebuilt." in outcome.data["issues"]
    tailoring["content_sha256"] = reviewed_content_sha256(PROFILE, job)
    outcome = asyncio.run(ApplicationReviewAgent().execute(message))
    assert outcome.data["verdict"] != "hold"
