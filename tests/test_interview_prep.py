"""Interview prep: packs from verified material only, honest gaps, mock feedback, API triggers."""

from __future__ import annotations

import stat
from pathlib import Path

from job_hunter.interview_prep import (
    answer_feedback,
    build_prep_pack,
    render_markdown,
    write_prep_pack,
)
from job_hunter.models import AuditEvent, Job
from scripts.interview_prep import export_markdown, mock_interview
from tests.test_phase_b_api import _owner, _service, world  # noqa: F401 - pytest fixture
from tests.test_tailoring_and_writing import PROFILE

JOB = {"id": 5, "title": "LLM Engineer", "company": "Acme AI", "location": "London, UK",
       "description": "Build RAG systems with LangChain and FAISS in Python. Kubernetes experience required. "
                      "C++ a plus."}
PACKET = {
    "answers": {"notice_period": {"value": "30 days", "source": "candidate_confirmed"},
                "salary_expectation": {"value": "", "source": "manual_required"}},
    "highlights": ["Built a RAG assistant over FAISS for clinical notes."],
    "cover_letter_hook": {"quote": "We build agents for hospitals.", "url": "https://acme.example"},
    "tailoring": {"key_skills": ["LangChain", "FAISS", "Python"]},
}


def test_pack_maps_requirements_to_verbatim_cv_evidence():
    pack = build_prep_pack(profile=PROFILE, job=JOB, packet=PACKET)
    by_tech = {item["technology"]: item["evidence"] for item in pack["requirements"]}
    cv_text = " ".join([PROFILE["summary"], *PROFILE["projects"],
                        *(b for role in PROFILE["experience"] for b in role["bullets"])])
    assert any(e["statement"] == "Built a RAG assistant over FAISS for clinical notes." for e in by_tech["FAISS"])
    for evidence in by_tech.values():
        for item in evidence:  # every anchor is verbatim CV text (wrapped lines re-joined)
            for part in item["statement"].split(" — "):
                assert " ".join(part.split()) in " ".join(cv_text.split())
    assert pack["gaps"] == ["Kubernetes"]  # never filled in
    assert pack["listed_only"] == ["C++", "Python"]  # in the skills list, no sentence shows them
    stages = {q["stage"] for q in pack["questions"]}
    assert {"screen", "technical", "system_design", "behavioural"} <= stages
    gap_question = next(q for q in pack["questions"] if q["gap"] == "Kubernetes")
    assert "honestly" in gap_question["why"] and gap_question["anchor"] == []


def test_consistency_brief_repeats_what_the_application_said():
    pack = build_prep_pack(profile=PROFILE, job=JOB, packet=PACKET)
    brief = pack["consistency"]
    assert brief["form_answers"] == {"notice_period": "30 days"}  # unresolved answers are left out
    assert brief["key_skills_on_cv"] == ["LangChain", "FAISS", "Python"]
    assert brief["cover_letter_quote"] == "We build agents for hospitals."
    notice = next(q for q in pack["questions"] if q["question"].startswith("What is your notice period"))
    assert notice["anchor"] == ["Application answer: 30 days"]
    markdown = render_markdown(pack)
    for heading in ("## Your evidence for each requirement", "## Gaps: answer honestly", "## Likely questions",
                    "## Questions to ask them", "## Consistency brief", "## Logistics"):
        assert heading in markdown


def test_pack_files_are_owner_only(tmp_path: Path):
    files = write_prep_pack(build_prep_pack(profile=PROFILE, job=JOB), tmp_path)
    for path in files.values():
        assert stat.S_IMODE(Path(path).stat().st_mode) == 0o600
    assert Path(files["markdown_path"]).parent.name == "job_5"


def test_mock_feedback_flags_claims_the_cv_does_not_support():
    pack = build_prep_pack(profile=PROFILE, job=JOB)
    gap = next(q for q in pack["questions"] if q["gap"] == "Kubernetes")
    invented = answer_feedback(gap, "Yes, I have deployed Kubernetes clusters for two years at scale.", pack)
    assert any("does not show" in item for item in invented)
    honest = answer_feedback(gap, "I have not used Kubernetes in production; I have containerised work and "
                                  "would learn it with a small cluster first.", pack)
    assert not any("does not show" in item for item in honest)
    technical = next(q for q in pack["questions"] if q["stage"] == "technical" and q["anchor"])
    assert any(item.startswith("Short") for item in answer_feedback(technical, "We did it.", pack))


def test_mock_interview_saves_an_owner_only_transcript(tmp_path: Path):
    pack = build_prep_pack(profile=PROFILE, job=JOB)
    answers = iter(["I built a RAG assistant over FAISS and LangChain, which improved recall for clinicians.",
                    "", "quit"])
    printed: list[str] = []
    path = mock_interview(pack, "technical", prompt_input=lambda _prompt: next(answers), out=printed.append,
                          private_dir=tmp_path)
    assert path is not None and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "Feedback:" in path.read_text(encoding="utf-8")


def test_export_writes_a_readable_markdown_copy(tmp_path: Path):
    pack = build_prep_pack(profile=PROFILE, job=JOB)
    path = export_markdown(render_markdown(pack), pack, tmp_path)
    assert path.name == "Acme AI - LLM Engineer - interview prep.md"


def _seed_job(world) -> int:  # noqa: F811 - the fixture
    with world.factory() as session:
        job = Job(fingerprint="prep", source="greenhouse", title=JOB["title"], company=JOB["company"],
                  description=JOB["description"], source_url="https://boards.greenhouse.io/acme/jobs/1",
                  pipeline_status="SUBMITTED")
        session.add(job)
        session.commit()
        return job.id


def test_api_writes_a_pack_with_the_read_private_scope(world):  # noqa: F811
    job_id = _seed_job(world)
    assert world.client.post(f"/api/v1/jobs/{job_id}/interview-prep").status_code == 401
    refused = world.client.post(f"/api/v1/jobs/{job_id}/interview-prep", headers=_service(world, ["read"], "r"))
    assert refused.status_code == 403
    response = world.client.post(f"/api/v1/jobs/{job_id}/interview-prep", params={"stage": "technical"},
                                 headers=_service(world, ["read_private"], "prep"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "written" and body["gaps"] == ["Kubernetes"]
    assert Path(body["files"]["markdown_path"]).is_file()
    assert "Interview prep: LLM Engineer at Acme AI" in body["markdown"]


def test_recording_an_interview_writes_a_pack_automatically(world):  # noqa: F811
    job_id = _seed_job(world)
    response = world.client.post(f"/api/v1/jobs/{job_id}/status", json={"status": "INTERVIEW"},
                                 headers=_owner(world))
    assert response.status_code == 200, response.text
    prep = response.json()["interview_prep"]
    assert prep["status"] == "written" and "pack" not in prep
    with world.factory() as session:
        events = session.query(AuditEvent).filter(AuditEvent.event_type == "interview_prep_written").all()
        assert events and events[-1].details["trigger"] == "automatic"
