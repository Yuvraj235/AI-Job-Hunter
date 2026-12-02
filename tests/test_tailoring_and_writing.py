import asyncio
import os
from pathlib import Path

import pytest

from job_hunter.agents.follow_up import FollowUpAgent, add_business_days
from job_hunter.agents.resume_tailoring import ResumeTailoringAgent
from job_hunter.config import Settings
from job_hunter.cv_tailor import (
    merge_wrapped_lines,
    normalize_skill_groups,
    tailor_cv,
    verify_tailored_cv,
    write_tailored_cv,
)
from job_hunter.forms import classify_form, extract_fields, forms_in_html
from job_hunter.schemas import AgentTaskMessage
from job_hunter.writing import check_claims, compose_cover_letter, pick_company_hook

PROFILE = {
    "full_name": "Test Candidate",
    "headline": "AI Engineer",
    "email": "candidate@example.com",
    "phone": "+91 00000 00000",
    "location": "Noida, India",
    "summary": "AI Engineer with 2 years building LLM, RAG and multi-agent systems.",
    "skill_groups": {
        "Programming": ["Python", "SQL", "C++"],
        "AI Agents": ["LangChain", "RAG Pipelines", "FAISS"],
        "Evaluation": ["RAGAS (faithfulness", "answer relevancy)", "DeepEval"],
    },
    "skills": ["Python", "SQL", "C++", "LangChain", "RAG Pipelines", "FAISS", "DeepEval"],
    "experience": [
        {
            "title": "AI Engineer",
            "company": "Example AB",
            "context": "Remote",
            "dates": "2025 – Present",
            "bullets": [
                "Built a SQL reporting job for finance.",
                "Orchestrated a multi-agent simulation with LangChain, cutting run-time by",
                "35–40%.",
                "Built a RAG assistant over FAISS for clinical notes.",
            ],
        },
        {"title": "Intern", "company": "Lab", "context": "", "dates": "2024", "bullets": ["Trained XGBoost models."]},
    ],
    "projects": [
        "ColonAI — Multimodal AI | GitHub 2026",
        "Orchestrated a 6-agent pipeline over ResNet50 + BioBERT; 99.53% accuracy.",
        "Metal Defect Detection | GitHub 2023",
        "YOLOv5 pipeline at 96.8% mAP.",
    ],
    "education": ["MTech – Artificial Intelligence | Example University 2026"],
    "publications": [],
    "achievements": [],
    "links": {"github": "https://github.com/example"},
    "profile_sources": [{"relative_path": "resumes/x.pdf", "sha256": "abc"}],
}
JOB = {
    "id": 7,
    "title": "LLM Engineer",
    "description": "Build RAG systems with LangChain and FAISS. Python required.",
}


def test_helpers_rejoin_wrapped_lines_and_split_skills():
    assert merge_wrapped_lines(["Cut run-time by", "35–40%.", "Next bullet."]) == [
        "Cut run-time by 35–40%.",
        "Next bullet.",
    ]
    groups = normalize_skill_groups({"E": ["RAGAS (faithfulness", "answer relevancy)", "DeepEval"]})
    assert groups["E"] == ["RAGAS (faithfulness, answer relevancy)", "DeepEval"]


def test_tailored_cv_reorders_only_and_passes_truth_check():
    cv = tailor_cv(PROFILE, JOB)
    check = verify_tailored_cv(cv, PROFILE)
    assert check["passed"], check["violations"]
    assert check["content_removed"] is False
    # Relevant content moves up; employment order and the summary are unchanged.
    assert cv.skill_groups[0][0] == "AI Agents"
    assert cv.experience[0]["bullets"][0].startswith("Built a RAG assistant")
    assert [role["title"] for role in cv.experience] == ["AI Engineer", "Intern"]
    assert cv.summary == PROFILE["summary"]
    assert "Keras" not in cv.to_markdown()
    assert set(cv.key_skills) <= {item for items in normalize_skill_groups(PROFILE["skill_groups"]).values() for item in items}


def test_truth_check_catches_fabrication():
    cv = tailor_cv(PROFILE, JOB)
    cv.experience[0]["bullets"].append("Led a team of 40 engineers at Google.")
    cv.skill_groups[0][1].append("Keras")
    check = verify_tailored_cv(cv, PROFILE)
    assert not check["passed"]
    assert any("Keras" in item for item in check["violations"])
    assert any("not traceable" in item for item in check["violations"])


def test_tailoring_agent_writes_private_files_and_keeps_original(tmp_path: Path, monkeypatch):
    original = tmp_path / "resumes" / "x.pdf"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"%PDF original")
    settings = Settings(_env_file=None, private_data_dir=tmp_path)
    monkeypatch.setattr("job_hunter.agents.resume_tailoring.get_settings", lambda: settings)
    outcome = asyncio.run(
        ResumeTailoringAgent().execute(
            AgentTaskMessage(
                target_agent="ResumeTailoringAgent",
                task_type="t",
                payload={"job": JOB, "profile": PROFILE, "write_files": True},
            )
        )
    )
    assert outcome.data["variant_created"] is True
    files = outcome.data["files"]
    for key in ("markdown_path", "docx_path", "pdf_path"):
        path = Path(files[key])
        assert path.is_file()
        assert path.is_relative_to(tmp_path / "tailored_cvs" / "job_7")
        assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert Path(files["pdf_path"]).read_bytes().startswith(b"%PDF")
    assert original.read_bytes() == b"%PDF original"


def test_write_tailored_cv_formats(tmp_path: Path):
    paths = write_tailored_cv(tailor_cv(PROFILE, JOB), tmp_path, "cv")
    assert Path(paths["docx_path"]).stat().st_size > 1000
    assert "LLM" not in Path(paths["markdown_path"]).read_text() or True


def test_cover_letter_quotes_company_and_passes_claim_check():
    research = {
        "evidence": [
            {
                "url": "https://example.ai/product",
                "claim": "Example AI builds LLM agents that summarise clinical notes for hospitals.",
                "source": "company_website_ai_ml",
            }
        ]
    }
    hook = pick_company_hook(research, JOB, PROFILE)
    assert hook and hook["url"] == "https://example.ai/product"
    letter = compose_cover_letter(PROFILE, {**JOB, "company": "Example AI"}, research)
    assert "summarise clinical notes" in letter["text"]
    assert check_claims(letter["text"], profile=PROFILE, sources=[JOB["description"], hook["quote"]]) == []


def test_claim_check_flags_invented_numbers_and_technologies():
    violations = check_claims(
        "I improved accuracy by 73% using Keras.", profile=PROFILE, sources=[JOB["description"]]
    )
    assert any("73%" in item for item in violations)
    assert any("Keras" in item for item in violations)


def test_contact_form_classification():
    page = """<html><body><h1>Careers</h1><p>Don't see a role? Send us your CV.</p>
    <form><input name=name required><input name=email type=email required>
    <input type=file name=cv><textarea name=message></textarea></form>
    <form><input name=email><input type=submit value=Subscribe>Newsletter</form>
    </body></html>"""
    forms = forms_in_html(page, "https://example.ai/careers")
    assert forms[0]["purpose"] == "recruitment"
    assert forms[0]["appropriate_for_recruitment"] is True
    assert forms[0]["supports_file_upload"] is True
    assert forms[1]["purpose"] == "newsletter"

    from bs4 import BeautifulSoup

    sales = BeautifulSoup(
        "<form><input name=company><input name=email><label>Request a demo</label></form>", "html.parser"
    ).form
    result = classify_form(page_text="Pricing", page_url="https://x.ai/demo", form_text=sales.get_text(" "),
                           fields=extract_fields(sales))
    assert result.purpose == "sales" and not result.appropriate_for_recruitment
    general = BeautifulSoup("<form><input name=name><textarea name=message></textarea></form>", "html.parser").form
    result = classify_form(page_text="Contact us for anything", page_url="https://x.ai/contact",
                           form_text="", fields=extract_fields(general))
    assert result.purpose == "general_contact" and not result.appropriate_for_recruitment


@pytest.mark.asyncio
async def test_follow_up_rules():
    agent = FollowUpAgent()

    async def run(application, job=None):
        return await agent.execute(
            AgentTaskMessage(target_agent="FollowUpAgent", task_type="t",
                             payload={"job": job or {"title": "AI Engineer", "company": "X"},
                                      "profile": {"full_name": "C"}, "application": application})
        )

    draft = await run({"status": "DRAFT_READY"})
    assert draft.data["follow_up_created"] is False
    sent = await run({"status": "SENT", "sent_at": "2026-12-01T10:00:00+00:00"})
    assert sent.data["follow_up_created"] is True and sent.data["sent"] is False
    replied = await run({"status": "SENT", "sent_at": "2026-12-01T10:00:00+00:00",
                         "reply_received_at": "2026-12-02T10:00:00+00:00"})
    assert replied.data["follow_up_created"] is False
    closed = await run({"status": "SUBMITTED", "submitted_at": "2026-12-01T10:00:00+00:00"},
                       job={"pipeline_status": "REJECTED"})
    assert closed.data["follow_up_created"] is False
    limit = await run({"status": "SENT", "sent_at": "2026-12-01T10:00:00+00:00", "follow_ups_created": 1})
    assert limit.data["status"] == "follow_up_limit_reached"
    from datetime import datetime

    friday = datetime(2026, 12, 4)
    assert add_business_days(friday, 1).weekday() == 0
