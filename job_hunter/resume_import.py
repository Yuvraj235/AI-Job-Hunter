from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path
from typing import Any

from docx import Document
from pypdf import PdfReader
from sqlalchemy.orm import Session

from job_hunter.config import get_settings
from job_hunter.models import CandidateProfile

SECTION_NAMES = {
    "PROFESSIONAL SUMMARY",
    "TECHNICAL SKILLS",
    "PROFESSIONAL EXPERIENCE",
    "KEY PROJECTS",
    "PUBLICATIONS",
    "EDUCATION",
    "CERTIFICATIONS & ACHIEVEMENTS",
}
SKILL_WORDS = {
    "Testing & QA": [
        "test case design",
        "test suites",
        "functional testing",
        "regression testing",
        "pytest",
        "playwright",
        "jira",
    ],
    "LLM / AI Evaluation": ["ragas", "deepeval", "precision", "recall", "f1", "roc-auc"],
    "AI-Assisted Dev": ["github copilot", "prompt engineering", "git", "github"],
    "AI Agents & GenAI": [
        "multi-agent orchestration",
        "langchain",
        "rag pipelines",
        "faiss",
        "pinecone",
        "chromadb",
        "openai api",
        "groq",
        "ollama",
    ],
    "Programming": ["python", "typescript", "javascript", "sql", "c++", "go", "c#"],
    "ML / CV / NLP": [
        "pytorch",
        "tensorflow",
        "scikit-learn",
        "hugging face",
        "xgboost",
        "shap",
        "opencv",
        "yolov5/v7",
        "clinical nlp",
    ],
    "MLOps / Cloud / Data": [
        "docker",
        "kubernetes",
        "ci/cd",
        "fastapi",
        "mlflow",
        "airflow",
        "aws",
        "gcp",
        "azure",
        "postgresql",
        "mongodb",
        "kafka",
    ],
}


def extract_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            raise ValueError("Encrypted resumes are not supported; provide an unlocked copy.")
        return "\n".join(page.extract_text(extraction_mode="layout") or "" for page in reader.pages)
    if suffix == ".docx":
        document = Document(str(path))
        return "\n".join(paragraph.text for paragraph in document.paragraphs)
    if suffix in {".txt", ".md"}:
        return path.read_text(encoding="utf-8")
    raise ValueError("Supported resume formats are PDF, DOCX, TXT, and Markdown.")


def _section_lines(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current = ""
    for line in text.splitlines():
        clean = " ".join(line.split()).strip()
        normalized = clean.upper()
        if normalized in SECTION_NAMES:
            current = normalized
            sections.setdefault(current, [])
        elif current:
            sections[current].append(clean)
    return sections


def _list_items(lines: list[str]) -> list[str]:
    return [
        line.lstrip("•*- ").strip()
        for line in lines
        if line.strip() and line.strip() not in {"•", "-"}
    ]


# The candidate's known profile URLs. They are used only to *recognise* a link that the CV
# text itself contains; a link that is not in the CV is never added to the profile.
DEFAULT_LINKS = {
    "linkedin": "https://www.linkedin.com/in/yuvrajpratapsingh23",
    "github": "https://github.com/Yuvraj235",
    "website": "https://yuvraj235.github.io",
}
LINK_PATTERNS = {
    "linkedin": re.compile(r"(?:https?://)?(?:[a-z]{2,3}\.)?linkedin\.com/in/([A-Za-z0-9_-]+)", re.I),
    "github": re.compile(r"(?:https?://)?github\.com/([A-Za-z0-9-]+)", re.I),
    "website": re.compile(r"(?:https?://)?([A-Za-z0-9-]+\.github\.io)\b", re.I),
}


UNVERIFIED_REFERENCE = {
    "verified": False,
    "verification": "unverified_configured_reference",
    "use_in_candidate_materials": False,
}


def _bare(url: str) -> str:
    return re.sub(r"^https?://(?:www\.)?", "", url.casefold()).rstrip("/")


def _cv_links(text: str) -> tuple[dict[str, str], dict[str, str]]:
    """Profile links read from the CV text, with provenance ("cv"; "missing" when absent).

    A configured link is never inserted when the CV does not contain it (Codex review item 6).
    """
    lowered = (text or "").casefold()
    links: dict[str, str] = {}
    provenance: dict[str, str] = {}
    for key, default in DEFAULT_LINKS.items():
        if _bare(default) in lowered:
            links[key], provenance[key] = default, "cv"
            continue
        match = LINK_PATTERNS[key].search(text or "")
        if match:
            value = match.group(1)
            links[key] = (
                f"https://www.linkedin.com/in/{value}" if key == "linkedin"
                else f"https://github.com/{value}" if key == "github"
                else f"https://{value.casefold()}"
            )
            provenance[key] = "cv"
        else:
            provenance[key] = "missing"
    return links, provenance


def extract_profile(text: str, relative_resume_path: str, sha256: str) -> dict[str, Any]:
    lines = [" ".join(line.split()).strip() for line in text.splitlines() if line.strip()]
    sections = _section_lines(text)
    email_match = re.search(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", text, re.I)
    phone_match = re.search(r"\+?\d[\d ()-]{8,}\d", text)
    links, link_provenance = _cv_links(text)
    summary = " ".join(_list_items(sections.get("PROFESSIONAL SUMMARY", [])))
    skill_groups: dict[str, list[str]] = {}
    skill_block = "\n".join(sections.get("TECHNICAL SKILLS", []))
    for line in skill_block.splitlines():
        if ":" in line:
            category, raw = line.split(":", 1)
            skill_groups[category.strip()] = [
                item.strip() for item in re.split(r",\s*", raw) if item.strip()
            ]

    experience: list[dict[str, Any]] = []
    current_experience: dict[str, Any] | None = None
    for line in sections.get("PROFESSIONAL EXPERIENCE", []):
        clean = line.lstrip("•*- ").strip()
        date_match = re.search(r"([A-Z][a-z]{2}\s+\d{4}\s*[–—-]\s*.+|\b20\d{2}\b)$", clean)
        if " | " in clean and date_match:
            if current_experience:
                experience.append(current_experience)
            left, right = clean.split(" | ", 1)
            date_text = date_match.group(1).strip()
            right = re.sub(r"\s{2,}", " ", right)
            company_and_context = right[: max(0, right.rfind(date_text))].strip(" ·|—–-")
            parts = re.split(r"\s+[·|]\s+", company_and_context, maxsplit=1)
            current_experience = {
                "title": left.strip(),
                "company": parts[0].strip() if parts else company_and_context,
                "context": parts[1].strip() if len(parts) > 1 else "",
                "dates": date_text,
                "bullets": [],
                "source": "resume_pdf",
            }
        elif current_experience and clean:
            current_experience["bullets"].append(clean)
    if current_experience:
        experience.append(current_experience)
    # PDF text wraps long bullets; re-join continuation lines and parenthesised skill lists.
    from job_hunter.cv_tailor import merge_wrapped_lines, normalize_skill_groups

    for entry in experience:
        entry["bullets"] = merge_wrapped_lines(entry["bullets"])
    skill_groups = normalize_skill_groups(skill_groups)

    education = _list_items(sections.get("EDUCATION", []))
    projects = _list_items(sections.get("KEY PROJECTS", []))
    publications = _list_items(sections.get("PUBLICATIONS", []))
    achievements = _list_items(sections.get("CERTIFICATIONS & ACHIEVEMENTS", []))

    location = ""
    for candidate in lines[:8]:
        match = re.search(r"\b(?:Noida|New Delhi|Delhi)\s*,\s*India\b", candidate, re.I)
        if match:
            location = " ".join(match.group(0).split())
            break

    return {
        # Which values were read from the CV text and which are configured fallbacks. Only
        # "cv" values may be presented as CV facts in packets (P0 audit item 6).
        "field_provenance": {
            "full_name": "cv" if lines else "missing",
            "headline": "cv" if len(lines) > 1 else "missing",
            "email": "cv" if email_match else "missing",
            "phone": "cv" if phone_match else "missing",
            "location": "cv" if location else "missing",
            "links": link_provenance,
        },
        "full_name": lines[0] if lines else "",
        "headline": lines[1] if len(lines) > 1 else "",
        "email": email_match.group(0) if email_match else "",
        "phone": phone_match.group(0).strip() if phone_match else "",
        # No fallback city: a location is used only when the CV states it or the candidate
        # confirms it (``candidate_confirmed``).
        "location": location,
        "summary": summary,
        "skill_groups": skill_groups,
        "skills": sorted(
            {skill for group in skill_groups.values() for skill in group}, key=str.casefold
        ),
        "experience": experience,
        "education": education,
        "projects": projects,
        "publications": publications,
        "achievements": achievements,
        "links": links,
        "profile_sources": [
            {
                "kind": "resume_pdf",
                "relative_path": relative_resume_path,
                "sha256": sha256,
                "authoritative": True,
            },
            {
                "kind": "linkedin_read_only_snapshot",
                "url": links.get("linkedin", ""),
                "authoritative": False,
                "automation_allowed": False,
                "verified": False,
                "verified_fields": [],
            },
            {
                "kind": "github_public_profile",
                "url": links.get("github", ""),
                "authoritative": False,
                "automation_allowed": False,
                "verified": False,
            },
        ],
        # Configured reference notes, kept for provenance only. They were not verified against
        # the live LinkedIn or GitHub pages and are never used as candidate facts in a CV,
        # letter, email, answer or form.
        "linkedin_snapshot": {
            **UNVERIFIED_REFERENCE,
            "headline": "Artificial Intelligence Engineer @REDACTED-EMPLOYER | LLMs · Multi-Agent Systems · RAG · Deep Learning · Full-Stack AI Products",
            "about_summary": "Builds production-grade AI systems for healthcare, legal tech, manufacturing, and defense; focuses on multi-agent workflows, LLM/RAG applications, computer vision, and MLOps.",
            "top_skills": [
                "Python",
                "Artificial Intelligence",
                "AI Agents",
                "Large Language Models",
                "GitHub Copilot",
            ],
            "source_url": DEFAULT_LINKS["linkedin"],
            "read_only_checked": False,
            "private_analytics_excluded": True,
        },
        "github_portfolio": [
            {**UNVERIFIED_REFERENCE, **item}
            for item in (
                {
                    "name": "Lex-Indic",
                    "url": "https://github.com/Yuvraj235/Lex-Indic-legal",
                    "note": "Configured description: an Indian legal-tech assistant and BNS transition engine.",
                },
                {
                    "name": "ColonAI",
                    "url": "https://github.com/Yuvraj235/Agentic_Multimodal_Colon_Cancer_AI",
                    "note": "Configured description: a multimodal colon-cancer screening research project.",
                },
                {
                    "name": "Black personal agent",
                    "url": "https://github.com/Yuvraj235/black-agent",
                    "note": "Configured description: a Telegram-controlled personal Mac agent with confirmation gates.",
                },
                {
                    "name": "Surface Metal Detection",
                    "url": "https://github.com/Yuvraj235/Surface-Metal-Detection",
                    "note": "Configured description: a machine-learning metal defect detection project.",
                },
                {
                    "name": "Resume matching engine",
                    "url": "https://github.com/Yuvraj235/Build-a-Resume-Matching-Engine_RedRobAI",
                    "note": "Configured description: a resume-matching project.",
                },
            )
        ],
        "candidate_policy": {
            "physical_base_country": "India",
            "relocation_enabled": False,
            "english_only": True,
            "linkedin_automation_enabled": False,
            "indeed_automation_enabled": False,
        },
    }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def import_resume(path: Path | str, session: Session) -> CandidateProfile:
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Resume file not found: {source}")
    digest = sha256_file(source)
    settings = get_settings()
    settings.resume_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = settings.resume_dir / f"{digest[:16]}{source.suffix.lower()}"
    if source != destination.resolve():
        if not destination.exists():
            shutil.copy2(source, destination)
            try:
                destination.chmod(0o600)
            except OSError:
                pass
    relative_path = destination.relative_to(settings.private_data_dir).as_posix()
    profile = extract_profile(extract_text(destination), relative_path, digest)

    record = session.get(CandidateProfile, 1)
    if record is None:
        record = CandidateProfile(id=1)
        session.add(record)
    previous_confirmed = dict((record.payload or {}).get("candidate_confirmed") or {})
    if previous_confirmed:
        profile["candidate_confirmed"] = previous_confirmed  # The candidate's own confirmations survive.
    record.full_name = profile.get("full_name", "")
    record.email = profile.get("email", "")
    record.location = profile.get("location", "")
    record.resume_hash = digest
    record.resume_path = relative_path
    record.payload = profile
    session.commit()
    try:
        settings.private_data_dir.chmod(0o700)
    except OSError:
        pass
    return record
