"""Interview preparation pack for one job, built only from verified material.

When a job reaches the interview stage (or an employer replies) the candidate gets a pack:
- the posting's requirements, each mapped to verbatim CV evidence, with STAR prompts;
- honest gaps (technologies the CV does not show) with a bridge prompt, never invented
  experience, plus skills that are only listed and need a concrete example ready;
- likely questions by stage (screen, technical, behavioural, AI-system design);
- verified company facts with their evidence URLs, and questions to ask;
- a consistency brief: what the application already said (headline, key skills, cover-letter
  highlights, form answers), so the interview matches it;
- logistics for interviewing remotely from India.

A terminal mock interview (``scripts/interview_prep.py --mock``) asks the pack's questions and
gives deterministic feedback with :func:`answer_feedback`; it flags any answer that claims a
technology the CV does not show.

Personal data: packs are written under ``data/private/interview_prep/`` (owner-only).
The pack format follows the interview-prep skill of the open-source ai-job-search project
(MIT); this is an independent implementation.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from job_hunter.application_review import job_requirements
from job_hunter.candidate_facts import verified_value
from job_hunter.cv_tailor import group_projects, merge_wrapped_lines
from job_hunter.taxonomy import detect_tech
from job_hunter.writing import company_hook_candidates

PACK_VERSION = "interview-prep:v1"
MAX_EVIDENCE = 3
STAR_PROMPTS = (
    "Situation: where was this, and what was at stake?",
    "Task: what were you responsible for?",
    "Action: what did you do yourself (say 'I', not 'we')?",
    "Result: what changed? Use only the numbers on your CV.",
)
BEHAVIOURAL = (
    ("Tell me about something you owned end to end.", "ownership"),
    ("Tell me about a time something you built failed or underperformed. What did you do?", "failure"),
    ("Describe a disagreement with a teammate or stakeholder and how it was resolved.", "conflict"),
    ("Tell me about a time the requirements were unclear.", "ambiguity"),
    ("How do you learn a tool you have never used under a deadline?", "learning"),
)
AI_SYSTEM_TERMS = {"LLM", "RAG", "LangChain", "LlamaIndex", "Multi-agent systems", "LLM evaluation", "Prompt engineering",
                   "Vector databases", "Fine-tuning", "RAGAS", "DeepEval"}
AI_SYSTEM_QUESTIONS = (
    "How do you evaluate a RAG or LLM system before and after release?",
    "A model answer is confidently wrong in production. How do you find the cause and stop it recurring?",
    "How would you cut the latency and cost of an LLM feature without losing quality?",
)


def _statements(profile: dict[str, Any]) -> list[tuple[str, str]]:
    """(where, statement) for every verified CV sentence: role bullets, projects, the summary."""
    found: list[tuple[str, str]] = []
    for role in profile.get("experience") or []:
        where = " · ".join(str(item) for item in (role.get("title"), role.get("company")) if item)
        found += [(where, bullet) for bullet in merge_wrapped_lines(role.get("bullets", []))]
    for project in group_projects(profile.get("projects") or []):
        text = f"{project['header']} — {project['description']}" if project["description"] else project["header"]
        found.append(("Project", text))
    if profile.get("summary"):
        found.append(("Summary", str(profile["summary"])))
    return found


def _skills_text(profile: dict[str, Any]) -> str:
    groups = profile.get("skill_groups") or {}
    items = [str(item) for values in groups.values() for item in (values or [])] if isinstance(groups, dict) else []
    return " ".join(items + [str(item) for item in profile.get("skills") or []])


def build_prep_pack(
    *,
    profile: dict[str, Any],
    job: dict[str, Any],
    research: dict[str, Any] | None = None,
    packet: dict[str, Any] | None = None,
    stage: str = "screen",
    now: datetime | None = None,
) -> dict[str, Any]:
    """The prep pack as a JSON-safe dict (see the module docstring)."""
    research = dict(research or {})
    packet = dict(packet or {})
    company = " ".join(str(job.get("company") or "").split()) or "the company"
    title = " ".join(str(job.get("title") or "").split()) or "the role"
    requirements = job_requirements(job)
    statements = _statements(profile)
    skills = detect_tech(_skills_text(profile))
    evidence: dict[str, list[dict[str, str]]] = {}
    for term in requirements:
        evidence[term] = [{"where": where, "statement": text} for where, text in statements
                          if term in detect_tech(text)][:MAX_EVIDENCE]
    shown = [term for term in requirements if evidence[term]]
    listed_only = [term for term in requirements if not evidence[term] and term in skills]
    gaps = [term for term in requirements if not evidence[term] and term not in skills]

    questions: list[dict[str, Any]] = []

    def ask(stage_name: str, question: str, why: str, anchor: list[str] | None = None, gap: str = "") -> None:
        questions.append({"stage": stage_name, "question": question, "why": why, "anchor": anchor or [], "gap": gap})

    headline = verified_value(profile, "headline")[0]
    ask("screen", "Tell me about yourself.", "Open with your CV headline and summary; end on why this role.",
        [item for item in (headline, str(profile.get("summary") or "")) if item])
    hooks = company_hook_candidates(research, job, profile)
    ask("screen", f"Why {company}?", "Use a verified company fact, not a generic compliment.",
        [f"\"{hook['quote']}\" ({hook['url']})" for hook in hooks[:2]])
    ask("screen", f"Why the {title} role?", "Connect two of the posting's requirements to your strongest evidence.",
        [item["statement"] for term in shown[:2] for item in evidence[term][:1]])
    location = " ".join(str(job.get("location") or "").split())
    ask("screen", "You would work remotely from India. How do you handle time-zone overlap"
        + (f" with a team in {location}?" if location else "?"),
        "Be specific about the overlap hours you can offer, in IST and their time zone.")
    answers = dict(packet.get("answers") or {})
    for key, label in (("salary_expectation", "What are your salary expectations?"),
                       ("notice_period", "What is your notice period / when could you start?")):
        given = answers.get(key) or {}
        value = str(given.get("value") or "") if isinstance(given, dict) else ""
        ask("screen", label, "Stay consistent with what the application said." if value else
            "Decide your answer before the call.", [f"Application answer: {value}"] if value else [])
    for term in shown:
        ask("technical", f"Walk me through work where you used {term}.", "Answer with STAR from this CV evidence.",
            [item["statement"] for item in evidence[term]])
    for term in listed_only:
        ask("technical", f"Give a concrete example of using {term}.",
            "It is in your skills list but no CV bullet shows it: have one real example ready, or say plainly "
            "how much you have used it.", gap=term)
    for term in gaps:
        ask("technical", f"Have you worked with {term}?",
            "Not on your CV. Say so honestly, then bridge: the closest thing you have done and how you would ramp up.",
            gap=term)
    if set(requirements) & AI_SYSTEM_TERMS or "LLM" in detect_tech(title):
        anchors = [item["statement"] for term in ("LLM evaluation", "RAGAS", "DeepEval", "RAG") for item in
                   evidence.get(term, [])[:1]]
        for question in AI_SYSTEM_QUESTIONS:
            ask("system_design", question, "Reason out loud: requirements, a baseline, metrics, then trade-offs.",
                anchors[:2])
    for question, theme in BEHAVIOURAL:
        ask("behavioural", question, f"STAR, about {theme}. Pick a CV bullet you can talk about for two minutes.")

    to_ask = [
        f"What would success look like for this {title} in the first 90 days?",
        "How does the team work across time zones, and which hours overlap with India?",
        "How is the team's work evaluated and shipped: who reviews it, and how often does it reach users?",
        f"What is the hardest open problem the team is working on at {company}?",
        "What does the interview process look like from here?",
    ]
    if set(requirements) & AI_SYSTEM_TERMS:
        to_ask.insert(2, "How do you evaluate model quality before and after a release?")

    tailoring = dict(packet.get("tailoring") or {})
    consistency = {
        "headline": headline,
        "key_skills_on_cv": list(tailoring.get("key_skills") or []),
        "cover_letter_highlights": list(packet.get("highlights") or []),
        "cover_letter_quote": (packet.get("cover_letter_hook") or {}).get("quote", ""),
        "form_answers": {key: value.get("value") for key, value in answers.items()
                         if isinstance(value, dict) and value.get("source") not in {"manual_required", None}
                         and not key.startswith("_")},
    }
    return {
        "version": PACK_VERSION,
        "created_at": (now or datetime.now(UTC)).isoformat(timespec="seconds"),
        "stage": stage,
        "job": {"id": job.get("id"), "title": title, "company": company, "location": location,
                "url": str(job.get("official_vacancy_url") or job.get("application_url") or job.get("source_url") or "")},
        "requirements": [{"technology": term, "evidence": evidence[term]} for term in requirements],
        "star": [{"technology": term, "anchor": evidence[term][0]["statement"], "prompts": list(STAR_PROMPTS)}
                 for term in shown],
        "gaps": gaps,
        "listed_only": listed_only,
        "questions": questions,
        "company_facts": hooks,
        "questions_to_ask": to_ask,
        "consistency": consistency,
        "logistics": [
            "Confirm the interview time in IST (Asia/Kolkata) and in the interviewer's time zone.",
            "Test the call link, camera, microphone and a backup internet connection beforehand.",
            "Have the exact CV version you applied with open (see the consistency brief).",
        ],
    }


def render_markdown(pack: dict[str, Any]) -> str:
    job = pack["job"]
    lines = [f"# Interview prep: {job['title']} at {job['company']}", ""]
    if job.get("url"):
        lines += [f"Posting: {job['url']}", ""]
    lines += [f"Stage: {pack['stage']} · prepared {pack['created_at']}", "", "## Your evidence for each requirement", ""]
    for item in pack["requirements"]:
        if item["evidence"]:
            lines.append(f"- **{item['technology']}**: " + " / ".join(e["statement"] for e in item["evidence"]))
    if pack["gaps"] or pack["listed_only"]:
        lines += ["", "## Gaps: answer honestly", ""]
        lines += [f"- **{term}**: not on your CV. Say so, then bridge to the closest thing you have done." for term in pack["gaps"]]
        lines += [f"- **{term}**: only in your skills list. Have one real example ready." for term in pack["listed_only"]]
    lines += ["", "## Likely questions", ""]
    for stage in ("screen", "technical", "system_design", "behavioural"):
        items = [q for q in pack["questions"] if q["stage"] == stage]
        if not items:
            continue
        lines += [f"### {stage.replace('_', ' ').title()}", ""]
        for question in items:
            lines.append(f"- **{question['question']}** {question['why']}")
            lines += [f"  - {anchor}" for anchor in question["anchor"]]
        lines.append("")
    if pack["star"]:
        lines += ["## STAR prompts", "", *[f"- {prompt}" for prompt in STAR_PROMPTS], ""]
    if pack["company_facts"]:
        lines += ["## Verified company facts", ""]
        lines += [f"- \"{fact['quote']}\" ({fact['url']})" for fact in pack["company_facts"]]
        lines.append("")
    lines += ["## Questions to ask them", "", *[f"- {item}" for item in pack["questions_to_ask"]], ""]
    consistency = pack["consistency"]
    lines += ["## Consistency brief (what your application said)", ""]
    if consistency.get("headline"):
        lines.append(f"- Headline: {consistency['headline']}")
    if consistency.get("key_skills_on_cv"):
        lines.append(f"- Key skills on the CV you sent: {', '.join(consistency['key_skills_on_cv'])}")
    lines += [f"- Cover letter highlight: {item}" for item in consistency.get("cover_letter_highlights") or []]
    if consistency.get("cover_letter_quote"):
        lines.append(f"- Company quote in your letter: \"{consistency['cover_letter_quote']}\"")
    lines += [f"- Form answer, {key}: {value}" for key, value in (consistency.get("form_answers") or {}).items()]
    lines += ["", "## Logistics", "", *[f"- {item}" for item in pack["logistics"]], ""]
    return "\n".join(lines)


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(temporary, path)


def write_prep_pack(pack: dict[str, Any], directory: Path) -> dict[str, str]:
    """Write ``prep.md`` and ``prep.json`` (owner-only) under ``directory/job_<id>/``."""
    folder = directory / f"job_{pack['job'].get('id') or 'adhoc'}"
    markdown, data = folder / "prep.md", folder / "prep.json"
    _write_private(markdown, render_markdown(pack).encode("utf-8"))
    _write_private(data, json.dumps(pack, indent=2, ensure_ascii=False).encode("utf-8"))
    return {"markdown_path": str(markdown), "json_path": str(data)}


_CLAIM = re.compile(r"\b(?:i(?:'ve| have)?|we(?:'ve| have)?)\s+(?:used|built|deployed|shipped|worked with|implemented|"
                    r"developed|run|ran|managed|designed|written|wrote|trained|fine-tuned|maintained)\b", re.I)
_NEGATION = re.compile(r"\b(?:not|never|haven't|have not|didn't|did not|no experience|don't|do not)\b", re.I)


def answer_feedback(question: dict[str, Any], answer: str, pack: dict[str, Any]) -> list[str]:
    """Deterministic feedback on a mock-interview answer (shape, evidence and honesty)."""
    feedback: list[str] = []
    words = len(re.findall(r"\b\w+\b", answer or ""))
    if words < 40:
        feedback.append(f"Short ({words} words): aim for about one to two minutes, with a concrete example.")
    elif words > 320:
        feedback.append(f"Long ({words} words): lead with the result, then the detail.")
    if question["stage"] in {"technical", "behavioural"} and question.get("gap") == "":
        lowered = (answer or "").casefold()
        if not re.search(r"\b(?:i|my)\b", lowered):
            feedback.append("Say what you did yourself ('I …'), not only what the team did.")
        if not re.search(r"\d|result|so that|which meant|reduced|improved|increased|cut", lowered):
            feedback.append("End with the result: what changed because of your work?")
    cv_terms = {item["technology"] for item in pack["requirements"] if item["evidence"]} | set(pack.get("listed_only") or [])
    unshown = set(pack.get("gaps") or [])
    for sentence in re.split(r"(?<=[.!?])\s+", answer or ""):
        claimed = detect_tech(sentence) & unshown
        if claimed and _CLAIM.search(sentence) and not _NEGATION.search(sentence):
            feedback.append(
                f"Careful: this claims experience with {', '.join(sorted(claimed))}, which your CV does not show. "
                "Interviewers check; describe the closest thing you have done instead."
            )
    anchors = " ".join(question.get("anchor") or [])
    if anchors and not (detect_tech(answer or "") & (detect_tech(anchors) | cv_terms)):
        feedback.append("Use the CV evidence listed for this question; the answer does not mention it.")
    if not feedback:
        feedback.append("Good: concrete, first person, consistent with your CV.")
    return feedback


def prepare_for_job(session: Any, job: Any, *, stage: str = "screen") -> dict[str, Any]:
    """Build and write the pack for a stored job (reads the profile, packet and company research).

    Returns ``{"status": "written", "files": {...}, "questions": n}`` or ``{"status": "skipped",
    "reason": ...}``; never raises for missing data.
    """
    from sqlalchemy import select

    from job_hunter.config import get_settings
    from job_hunter.models import Application, CandidateProfile, CompanyResearch
    from job_hunter.orchestrator import _job_payload, _profile_payload, company_key

    profile = _profile_payload(session.get(CandidateProfile, 1))
    if not profile.get("experience") and not profile.get("summary"):
        return {"status": "skipped", "reason": "No imported CV: import your CV first."}
    record = session.scalar(select(CompanyResearch).where(CompanyResearch.company_key == company_key(job.company)))
    research = {**dict(record.research or {}), "evidence": list(record.evidence or [])} if record else {}
    application = session.scalar(
        select(Application).where(Application.job_id == job.id, Application.channel == "official_application_url")
    )
    packet: dict[str, Any] = {}
    if application is not None:
        result = dict(application.result or {})
        packet = {
            "answers": {k: v for k, v in dict(application.answers or {}).items() if not k.startswith("_")},
            "tailoring": dict(result.get("tailoring") or {}),
            **{k: (result.get("packet") or {}).get(k) for k in ("highlights", "cover_letter_hook")},
        }
    pack = build_prep_pack(profile=profile, job=_job_payload(job), research=research, packet=packet, stage=stage)
    files = write_prep_pack(pack, get_settings().private_data_dir / "interview_prep")
    return {"status": "written", "files": files, "questions": len(pack["questions"]), "gaps": pack["gaps"],
            "pack": pack, "markdown": render_markdown(pack)}
