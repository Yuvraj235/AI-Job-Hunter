"""Truth-preserving CV tailoring and rendering (Markdown, DOCX, PDF).

Tailoring here means *selection and ordering of existing CV content*:
* skill groups and the skills inside them are reordered by relevance to the job;
* bullets inside each role, and projects, are reordered by relevance;
* a "Key skills for this role" line lists only skills already in the CV.
Employment history order, dates, titles, employers, metrics and the summary are kept
verbatim. Nothing is invented. ``verify_tailored_cv`` proves every line traces back to
the imported CV, and the original resume file is never modified.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from job_hunter.candidate_facts import field_source, verified_links, verified_value
from job_hunter.taxonomy import detect_tech

CONTINUATION_RE = re.compile(r"^[a-z0-9(%~+&,;:]")
PDF_REPLACEMENTS = {
    "–": "-",
    "—": "-",
    "·": "|",
    "→": "->",
    "≥": ">=",
    "≤": "<=",
    "’": "'",
    "‘": "'",
    "“": '"',
    "”": '"',
    "•": "-",
    "…": "...",
    " ": " ",
}


def merge_wrapped_lines(lines: list[str]) -> list[str]:
    """Re-join PDF-wrapped bullet lines (continuations start lowercase / with digits)."""
    merged: list[str] = []
    for raw in lines:
        line = " ".join(str(raw).split())
        if not line:
            continue
        if merged and (CONTINUATION_RE.match(line) or merged[-1].endswith(("+", ",", "–", "-", "("))):
            merged[-1] = f"{merged[-1]} {line}"
        else:
            merged.append(line)
    return merged


def group_projects(lines: list[str]) -> list[dict[str, str]]:
    projects: list[dict[str, str]] = []
    for raw in lines:
        line = " ".join(str(raw).split())
        if not line:
            continue
        if " | " in line or not projects:
            projects.append({"header": line, "description": ""})
        else:
            current = projects[-1]
            current["description"] = f"{current['description']} {line}".strip()
    return projects


def normalize_skill_groups(groups: dict[str, list[str]]) -> dict[str, list[str]]:
    """Re-join skills that the importer split inside parentheses, e.g. 'RAGAS (faithfulness'."""
    fixed: dict[str, list[str]] = {}
    for name, items in (groups or {}).items():
        out: list[str] = []
        buffer = ""
        for item in items:
            piece = str(item).strip()
            if buffer:
                buffer = f"{buffer}, {piece}"
                if buffer.count("(") <= buffer.count(")"):
                    out.append(buffer)
                    buffer = ""
                continue
            if piece.count("(") > piece.count(")"):
                buffer = piece
            else:
                out.append(piece)
        if buffer:
            out.append(buffer)
        fixed[name] = out
    return fixed


def _relevance(text: str, job_terms: set[str], keywords: set[str]) -> int:
    hits = len(detect_tech(text) & job_terms) * 3
    lowered = text.casefold()
    hits += sum(1 for word in keywords if word in lowered)
    return hits


def _job_keywords(job: dict[str, Any]) -> set[str]:
    words = re.findall(r"[a-z][a-z+#.-]{3,}", f"{job.get('title', '')} {job.get('description', '')}".casefold())
    stop = {
        "with", "that", "this", "will", "your", "have", "from", "they", "their", "about", "team",
        "work", "working", "experience", "years", "role", "company", "including", "ability",
        "strong", "skills", "must", "should", "would", "what", "more", "into", "also", "such",
        "other", "within", "across", "using", "build", "building", "help", "join", "looking",
    }
    return {word for word in words if word not in stop}


@dataclass
class TailoredCV:
    header: dict[str, Any]
    summary: str
    key_skills: list[str]
    skill_groups: list[tuple[str, list[str]]]
    experience: list[dict[str, Any]]
    projects: list[dict[str, str]]
    education: list[str]
    publications: list[str]
    achievements: list[str]
    changes: dict[str, Any] = field(default_factory=dict)

    def to_markdown(self) -> str:
        h = self.header
        contact = " · ".join(
            item for item in [h.get("location"), h.get("email"), h.get("phone"),
                              *[link for link in (h.get("links") or {}).values() if link]] if item
        )
        lines = [f"# {h.get('full_name', '')}", ""]
        if h.get("headline"):
            lines += [f"**{h['headline']}**", ""]
        if contact:
            lines += [contact, ""]
        if self.summary:
            lines += ["## Professional Summary", "", self.summary, ""]
        if self.key_skills:
            lines += [f"**Key skills for this role:** {', '.join(self.key_skills)}", ""]
        lines += ["## Technical Skills", ""]
        lines += [f"- **{name}:** {', '.join(items)}" for name, items in self.skill_groups]
        lines += ["", "## Professional Experience", ""]
        for role in self.experience:
            meta = " · ".join(item for item in [role.get("company"), role.get("context"), role.get("dates")] if item)
            lines += [f"### {role.get('title', '')}", f"*{meta}*", ""]
            lines += [f"- {bullet}" for bullet in role.get("bullets", [])]
            lines.append("")
        if self.projects:
            lines += ["## Key Projects", ""]
            for project in self.projects:
                lines.append(f"- **{project['header']}**" + (f" — {project['description']}" if project["description"] else ""))
            lines.append("")
        for title, items in (("Publications", self.publications), ("Education", self.education),
                             ("Certifications & Achievements", self.achievements)):
            if items:
                lines += [f"## {title}", ""] + [f"- {item}" for item in items] + [""]
        return "\n".join(lines).strip() + "\n"


def tailor_cv(profile: dict[str, Any], job: dict[str, Any], match_details: dict[str, Any] | None = None) -> TailoredCV:
    match_details = match_details or {}
    job_text = f"{job.get('title', '')}\n{job.get('description', '')}"
    job_terms = detect_tech(job_text)
    keywords = _job_keywords(job)
    groups = normalize_skill_groups(profile.get("skill_groups") or {})

    def skill_score(skill: str) -> int:
        return _relevance(skill, job_terms, keywords)

    ordered_groups: list[tuple[str, list[str]]] = []
    for name, items in groups.items():
        ranked = sorted(items, key=lambda item: -skill_score(item))  # stable for ties
        ordered_groups.append((name, ranked))
    ordered_groups.sort(key=lambda pair: -sum(skill_score(item) for item in pair[1]))

    all_skills = [item for _, items in ordered_groups for item in items]
    key_skills = [item for item in all_skills if skill_score(item) > 0][:10]

    experience: list[dict[str, Any]] = []
    for role in profile.get("experience") or []:
        bullets = merge_wrapped_lines(role.get("bullets", []))
        ranked = sorted(bullets, key=lambda bullet: -_relevance(bullet, job_terms, keywords))
        experience.append({**{k: role.get(k, "") for k in ("title", "company", "context", "dates")}, "bullets": ranked})

    projects = group_projects(profile.get("projects") or [])
    projects.sort(key=lambda item: -_relevance(f"{item['header']} {item['description']}", job_terms, keywords))

    # Header facts only when read from the CV text or confirmed by the candidate; a configured
    # fallback city or profile link is never written into a CV.
    header = verified_header(profile)
    original_group_order = list(groups.keys())
    changes = {
        "operations": [
            "Reordered skill groups and skills by relevance to the job.",
            "Reordered bullets within each role and reordered projects by relevance.",
            "Added a 'Key skills for this role' line containing only skills already in the CV.",
        ],
        "skill_group_order": {"original": original_group_order, "tailored": [name for name, _ in ordered_groups]},
        "key_skills": key_skills,
        "job_technologies_detected": sorted(job_terms),
        "missing_required_not_added": match_details.get("missing_required", []),
        "content_removed": False,
        "content_added": False,
        "employment_order_changed": False,
    }
    return TailoredCV(
        header=header,
        summary=str(profile.get("summary") or ""),
        key_skills=key_skills,
        skill_groups=ordered_groups,
        experience=experience,
        projects=projects,
        education=[str(item) for item in profile.get("education") or []],
        publications=[str(item) for item in profile.get("publications") or []],
        achievements=[str(item) for item in profile.get("achievements") or []],
        changes=changes,
    )


def tailored_content_sha256(profile: dict[str, Any], job: dict[str, Any]) -> str:
    """The version identity of the CV ``tailor_cv`` would produce for this job: the same value
    ``verify_tailored_cv`` reports as ``rendered_sha256`` (match details do not affect it)."""
    return hashlib.sha256(tailor_cv(profile, job).to_markdown().encode("utf-8")).hexdigest()


def verified_header(profile: dict[str, Any]) -> dict[str, Any]:
    """CV header values with provenance ``cv`` or ``candidate_confirmed`` only."""
    return {
        "full_name": verified_value(profile, "full_name")[0],
        "headline": verified_value(profile, "headline")[0],
        "email": verified_value(profile, "email")[0],
        "phone": verified_value(profile, "phone")[0],
        "location": verified_value(profile, "location")[0],
        "links": verified_links(profile),
    }


def _norm(value: Any) -> str:
    return " ".join(str(value or "").split())


def _verify_header(cv: TailoredCV, profile: dict[str, Any]) -> list[str]:
    violations: list[str] = []
    allowed = verified_header(profile)
    header = dict(cv.header or {})
    for key in ("full_name", "headline", "email", "phone", "location"):
        value = _norm(header.get(key))
        if value and value != _norm(allowed[key]):
            source = field_source(profile, key)
            violations.append(
                f"Header {key} '{value[:80]}' is not a verified CV or candidate-confirmed value ({source})."
            )
    allowed_links = {_norm(url).rstrip("/").casefold() for url in allowed["links"].values()}
    for key, url in dict(header.get("links") or {}).items():
        if url and _norm(url).rstrip("/").casefold() not in allowed_links:
            violations.append(f"Header link {key} '{str(url)[:80]}' is not in the CV or confirmed by the candidate.")
    unknown = set(header) - {"full_name", "headline", "email", "phone", "location", "links"}
    if unknown:
        violations.append("Header contains fields that are not CV facts: " + ", ".join(sorted(unknown)))
    return violations


def verify_tailored_cv(cv: TailoredCV, profile: dict[str, Any]) -> dict[str, Any]:
    """Prove that every statement in the tailored CV exists in the imported CV.

    Every rendered field is checked: header facts (provenance ``cv`` or candidate-confirmed
    only — no fallback city or configured link), summary, skills, roles and their context,
    bullets, projects, education, publications and achievements. Any sentence that is not a
    verbatim CV statement — first or third person — fails.
    """
    violations: list[str] = _verify_header(cv, profile)
    source_blob = " ".join(
        [str(profile.get("summary") or "")]
        + [str(item) for item in profile.get("projects") or []]
        + [str(b) for role in profile.get("experience") or [] for b in role.get("bullets", [])]
    )
    normalized_source = " ".join(source_blob.split())
    source_skills = {
        " ".join(str(item).split())
        for items in normalize_skill_groups(profile.get("skill_groups") or {}).values()
        for item in items
    }
    if cv.summary != str(profile.get("summary") or ""):
        violations.append("Summary differs from the CV summary.")
    for _, items in cv.skill_groups:
        for item in items:
            if " ".join(item.split()) not in source_skills:
                violations.append(f"Skill not in CV: {item}")
    for item in cv.key_skills:
        if " ".join(item.split()) not in source_skills:
            violations.append(f"Key skill not in CV: {item}")
    original_roles = [(r.get("title"), r.get("company"), r.get("dates")) for r in profile.get("experience") or []]
    tailored_roles = [(r.get("title"), r.get("company"), r.get("dates")) for r in cv.experience]
    if original_roles != tailored_roles:
        violations.append("Employment history (titles, employers, dates or order) changed.")
    original_context = [_norm(r.get("context")) for r in profile.get("experience") or []]
    if [_norm(r.get("context")) for r in cv.experience] != original_context:
        violations.append("Role context (team, location or employer detail) differs from the CV.")
    for role in cv.experience:
        for bullet in role["bullets"]:
            if " ".join(bullet.split()) not in normalized_source:
                violations.append(f"Bullet not traceable to CV: {bullet[:80]}")
    group_names = {_norm(name) for name in (profile.get("skill_groups") or {})}
    for name, _items in cv.skill_groups:
        if _norm(name) not in group_names:
            violations.append(f"Skill group not in CV: {name}")
    for label, items, key in (
        ("Education", cv.education, "education"),
        ("Publication", cv.publications, "publications"),
        ("Achievement", cv.achievements, "achievements"),
    ):
        source_items = {_norm(item) for item in profile.get(key) or []}
        for item in items:
            if _norm(item) not in source_items:
                violations.append(f"{label} not in CV: {str(item)[:80]}")
    if cv.changes.get("content_added"):
        violations.append("The tailoring step reports added content; only reordering and selection are allowed.")
    for project in cv.projects:
        for part in (project["header"], project["description"]):
            if part and " ".join(part.split()) not in normalized_source:
                violations.append(f"Project text not traceable to CV: {part[:80]}")
    numbers_in_cv = set(re.findall(r"\d+(?:\.\d+)?%?", normalized_source + " " + " ".join(source_skills)))
    rendered = cv.to_markdown()
    for number in set(re.findall(r"\d+(?:\.\d+)?%?", " ".join(b for r in cv.experience for b in r["bullets"]))):
        if number not in numbers_in_cv:
            violations.append(f"Metric not in CV: {number}")
    original_bullets = sorted(" ".join(b.split()) for r in profile.get("experience") or [] for b in r.get("bullets", []))
    tailored_joined = " ".join(" ".join(b.split()) for r in cv.experience for b in r["bullets"])
    removed = [b for b in original_bullets if b not in tailored_joined]
    return {
        "passed": not violations,
        "violations": violations,
        "content_removed": bool(removed),
        "rendered_sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
    }


#: A non-ASCII dash joined to a year ("2023 – 2025", "Mar 2023 – Present"): some ATS imports
#: split date ranges only on "-" and drop the date.
_YEAR = r"(?<!\d)(?:19|20)\d{2}(?!\d)"
_DATE_RANGE_DASH = re.compile(
    r"(?<=(?<!\d)(?:19|20)\d\d)[^\S\n]*[\u2010-\u2015\u2212][^\S\n]*(?=[A-Za-z\d])"
    rf"|[^\S\n]*[\u2010-\u2015\u2212][^\S\n]*(?=(?:[A-Za-z]{{3,9}}\.?\s+)?{_YEAR}|present\b|current\b|now\b)",
    re.I,
)


def ats_dates(value: str) -> str:
    """Display form for DOCX/PDF: a dash joined to a year becomes " - " ("2025 – Present").

    Formatting only: the CV's stored text (compared by the truth check) is never changed, and
    dashes elsewhere ("35–40%", "AI – NLP") are left alone.
    """
    return _DATE_RANGE_DASH.sub(" - ", str(value or ""))


def _pdf_text(value: str, unicode_font: bool) -> str:
    value = ats_dates(value)
    if unicode_font:
        return value
    for old, new in PDF_REPLACEMENTS.items():
        value = value.replace(old, new)
    return value.encode("latin-1", errors="replace").decode("latin-1")


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_bytes(data)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def render_docx(cv: TailoredCV, path: Path) -> Path:
    from docx import Document
    from docx.shared import Pt

    document = Document()
    style = document.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(10)
    document.add_heading(cv.header.get("full_name", ""), level=0)
    if cv.header.get("headline"):
        document.add_paragraph(cv.header["headline"]).runs[0].bold = True
    contact = " · ".join(
        item for item in [cv.header.get("location"), cv.header.get("email"), cv.header.get("phone"),
                          *cv.header.get("links", {}).values()] if item
    )
    if contact:
        document.add_paragraph(contact)
    if cv.summary:
        document.add_heading("Professional Summary", level=1)
        document.add_paragraph(cv.summary)
    if cv.key_skills:
        paragraph = document.add_paragraph()
        paragraph.add_run("Key skills for this role: ").bold = True
        paragraph.add_run(", ".join(cv.key_skills))
    document.add_heading("Technical Skills", level=1)
    for name, items in cv.skill_groups:
        paragraph = document.add_paragraph(style="List Bullet")
        paragraph.add_run(f"{name}: ").bold = True
        paragraph.add_run(", ".join(items))
    document.add_heading("Professional Experience", level=1)
    for role in cv.experience:
        paragraph = document.add_paragraph()
        paragraph.add_run(role.get("title", "")).bold = True
        meta = " · ".join(item for item in [role.get("company"), role.get("context"), role.get("dates")] if item)
        if meta:
            paragraph.add_run(f" — {meta}").italic = True
        for bullet in role["bullets"]:
            document.add_paragraph(bullet, style="List Bullet")
    if cv.projects:
        document.add_heading("Key Projects", level=1)
        for project in cv.projects:
            paragraph = document.add_paragraph(style="List Bullet")
            paragraph.add_run(project["header"]).bold = True
            if project["description"]:
                paragraph.add_run(f" — {project['description']}")
    for title, items in (("Publications", cv.publications), ("Education", cv.education),
                         ("Certifications & Achievements", cv.achievements)):
        if items:
            document.add_heading(title, level=1)
            for item in items:
                document.add_paragraph(item, style="List Bullet")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    for paragraph in document.paragraphs:
        for run in paragraph.runs:
            run.text = ats_dates(run.text)
    document.save(str(path))
    os.chmod(path, 0o600)
    return path


UNICODE_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
)


def render_pdf(cv: TailoredCV, path: Path) -> Path | None:
    try:
        from fpdf import FPDF
    except ImportError:
        return None
    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(auto=True, margin=14)
    pdf.set_margins(14, 12, 14)
    pdf.add_page()
    font_path = next((candidate for candidate in UNICODE_FONT_CANDIDATES if Path(candidate).is_file()), "")
    unicode_font = bool(font_path)
    family = "Helvetica"
    if unicode_font:
        pdf.add_font("CVFont", "", font_path)
        pdf.add_font("CVFont", "B", font_path)
        pdf.add_font("CVFont", "I", font_path)
        family = "CVFont"
    width = pdf.w - pdf.l_margin - pdf.r_margin

    def text(value: str, size: float = 9.5, style: str = "", gap: float = 1.2) -> None:
        pdf.set_font(family, style, size)
        pdf.multi_cell(width, size * 0.48, _pdf_text(value, unicode_font), new_x="LMARGIN", new_y="NEXT")
        pdf.ln(gap)

    def heading(value: str) -> None:
        pdf.ln(1.5)
        text(value.upper(), 10.5, "B", 0.6)
        pdf.set_draw_color(150, 160, 170)
        pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
        pdf.ln(1.5)

    text(cv.header.get("full_name", ""), 17, "B", 0.5)
    if cv.header.get("headline"):
        text(cv.header["headline"], 10, "B", 0.5)
    contact = " | ".join(
        item for item in [cv.header.get("location"), cv.header.get("email"), cv.header.get("phone"),
                          *cv.header.get("links", {}).values()] if item
    )
    if contact:
        text(contact, 8.5)
    if cv.summary:
        heading("Professional Summary")
        text(cv.summary)
    if cv.key_skills:
        text("Key skills for this role: " + ", ".join(cv.key_skills), 9.5, "B")
    heading("Technical Skills")
    for name, items in cv.skill_groups:
        text(f"{name}: {', '.join(items)}", 9)
    heading("Professional Experience")
    for role in cv.experience:
        meta = " | ".join(item for item in [role.get("company"), role.get("context"), role.get("dates")] if item)
        text(f"{role.get('title', '')} — {meta}", 9.8, "B", 0.6)
        for bullet in role["bullets"]:
            text(f"- {bullet}", 9, gap=0.6)
        pdf.ln(0.8)
    if cv.projects:
        heading("Key Projects")
        for project in cv.projects:
            text(project["header"], 9.4, "B", 0.4)
            if project["description"]:
                text(project["description"], 9, gap=0.8)
    for title, items in (("Publications", cv.publications), ("Education", cv.education),
                         ("Certifications & Achievements", cv.achievements)):
        if items:
            heading(title)
            for item in items:
                text(f"- {item}", 9, gap=0.5)
    _write_private(path, bytes(pdf.output()))
    return path


def write_tailored_cv(cv: TailoredCV, directory: Path, stem: str) -> dict[str, str]:
    """Write Markdown, DOCX and (if fpdf2 is installed) PDF versions. Returns absolute paths."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    markdown_path = directory / f"{stem}.md"
    _write_private(markdown_path, cv.to_markdown().encode("utf-8"))
    docx_path = render_docx(cv, directory / f"{stem}.docx")
    pdf_path = render_pdf(cv, directory / f"{stem}.pdf")
    return {
        "markdown_path": str(markdown_path),
        "docx_path": str(docx_path),
        "pdf_path": str(pdf_path) if pdf_path else "",
    }
