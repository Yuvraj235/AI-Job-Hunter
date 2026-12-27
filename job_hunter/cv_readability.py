"""Can an applicant-tracking system read the tailored CV PDF?

Employers' ATS software reads a CV through the PDF's text layer, not by looking at it. A PDF can
look right and still lose the candidate's name, a whole role or every date to the parser. This
check extracts the text layer the way a parser does (pypdf first, Poppler ``pdftotext`` as a
fallback) and confirms that what the CV says is actually there:
- the name, email and phone;
- every section heading, role title, employer and bullet;
- at most two pages;
- date ranges written with an ASCII hyphen (some ATS imports split ranges only on "-" and drop a
  date joined by an en dash).

It never changes the CV. The result is recorded with the tailored CV and shown to the reviewer
(:mod:`job_hunter.agents.application_review`); a failing CV is held for the owner.

The approach follows ``verify_pdf.py`` of the open-source ai-job-search project (MIT); this is an
independent implementation.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import unicodedata
from pathlib import Path
from typing import Any

from job_hunter.cv_tailor import TailoredCV

MAX_PAGES = 2
MIN_CHARACTERS = 200
MAX_LISTED = 10

TYPOGRAPHIC_FOLDS = str.maketrans({
    "‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-",
    "−": "-", " ": " ", "·": "|", "•": "-", "…": "...", "→": "->",
    "≥": ">=", "≤": "<=",
})
NON_ASCII_DASHES = "‐‑‒–—―−"
_YEAR = r"(?<!\d)(?:19|20)\d{2}(?!\d)"
NON_ASCII_DATE_RANGE = re.compile(
    rf"{_YEAR}[^\S\n]*[{NON_ASCII_DASHES}]|[{NON_ASCII_DASHES}][^\S\n]*(?:{_YEAR}|present|current|now)\b", re.I
)
SECTION_HEADINGS = {
    "Professional Summary": "summary",
    "Technical Skills": "skill_groups",
    "Professional Experience": "experience",
    "Key Projects": "projects",
    "Publications": "publications",
    "Education": "education",
    "Certifications & Achievements": "achievements",
}


def fold(text: str) -> str:
    """Comparison form: NFC, typographic punctuation folded, whitespace removed, casefolded.

    Whitespace is removed entirely because PDF text layers often split or join words at line
    wraps; letters, digits and punctuation must still all be there, in order.
    """
    text = unicodedata.normalize("NFC", text or "").translate(TYPOGRAPHIC_FOLDS)
    return "".join(text.split()).casefold()


def _extract_pypdf(path: Path) -> tuple[str, int] | None:
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    try:
        reader = PdfReader(str(path))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        pages = len(reader.pages)
    except Exception:  # noqa: BLE001 - a broken PDF falls through to the next extractor
        return None
    return (text, pages) if fold(text) else None


def _extract_pdftotext(path: Path) -> tuple[str, int] | None:
    pdftotext, pdfinfo = shutil.which("pdftotext"), shutil.which("pdfinfo")
    if not pdftotext or not pdfinfo:
        return None
    try:
        text = subprocess.run([pdftotext, "-layout", "-enc", "UTF-8", str(path), "-"], check=True,
                              capture_output=True, text=True, timeout=60).stdout
        info = subprocess.run([pdfinfo, str(path)], check=True, capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"^Pages:\s+(\d+)", info, re.M)
    return (text, int(match.group(1)) if match else 0) if fold(text) else None


def extract_text_layer(path: Path | str) -> tuple[str, int, str]:
    """(text, pages, extractor) as an ATS parser sees it; extractor "" when none could read it."""
    path = Path(path)
    for name, extractor in (("pypdf", _extract_pypdf), ("pdftotext", _extract_pdftotext)):
        result = extractor(path)
        if result is not None:
            return result[0], result[1], name
    return "", 0, ""


def non_ascii_date_ranges(text: str) -> list[str]:
    """Lines where a year is joined to a non-ASCII dash (raw text, never folded)."""
    hits = []
    for match in NON_ASCII_DATE_RANGE.finditer(text or ""):
        start = text.rfind("\n", 0, match.start()) + 1
        end = text.find("\n", match.end())
        line = " ".join(text[start : end if end != -1 else len(text)].split())
        if line not in hits:
            hits.append(line[:120])
    return hits


def expected_strings(cv: TailoredCV) -> list[tuple[str, str]]:
    """(label, text) pairs the PDF's text layer must contain, in CV order."""
    header = cv.header or {}
    items: list[tuple[str, str]] = []
    for key in ("full_name", "email"):
        if header.get(key):
            items.append((key, str(header[key])))
    for heading, attribute in SECTION_HEADINGS.items():
        if getattr(cv, attribute, None):
            items.append(("heading", heading))
    for role in cv.experience:
        for key in ("title", "company"):
            if role.get(key):
                items.append((f"role {key}", str(role[key])))
        items.extend(("bullet", str(bullet)) for bullet in role.get("bullets", []))
    for project in cv.projects:
        items.append(("project", str(project.get("header") or "")))
    items.extend(("education", str(item)) for item in cv.education)
    return [(label, text) for label, text in items if text.strip()]


def check_cv_pdf(pdf_path: Path | str | None, cv: TailoredCV, *, max_pages: int = MAX_PAGES) -> dict[str, Any]:
    """Readability of the tailored CV's PDF for applicant-tracking software.

    Returns ``{"status": "pass" | "fail" | "unavailable", "extractor", "pages", "characters",
    "checked", "missing", "problems", "warnings"}``. "unavailable" means no PDF or no extractor:
    nothing is claimed about readability.
    """
    result: dict[str, Any] = {"status": "unavailable", "extractor": "", "pages": 0, "characters": 0,
                              "checked": 0, "missing": [], "problems": [], "warnings": []}
    if not pdf_path or not Path(pdf_path).is_file():
        result["problems"].append("No PDF was written, so ATS readability could not be checked.")
        return result
    text, pages, extractor = extract_text_layer(pdf_path)
    result.update(extractor=extractor, pages=pages)
    if not extractor:
        result["problems"].append("No text could be extracted from the PDF (no text layer, or no extractor installed).")
        result["status"] = "fail" if Path(pdf_path).stat().st_size else "unavailable"
        return result
    layer = fold(text)
    result["characters"] = len(layer)
    problems: list[str] = []
    if len(layer) < MIN_CHARACTERS:
        problems.append(f"The text layer has only {len(layer)} characters; an ATS would see an almost empty CV.")
    if pages > max_pages:
        problems.append(f"The CV is {pages} pages; keep it to {max_pages}.")
    expected = expected_strings(cv)
    result["checked"] = len(expected)
    missing = [f"{label}: {value[:80]}" for label, value in expected if fold(value) not in layer]
    phone = re.sub(r"\D", "", str((cv.header or {}).get("phone") or ""))
    if phone and phone not in re.sub(r"\D", "", text):
        missing.insert(0, "phone")
    if missing:
        problems.append(f"{len(missing)} item(s) from the CV are missing from the PDF's text layer.")
    result["missing"] = missing[:MAX_LISTED]
    dashes = non_ascii_date_ranges(text)
    if dashes:
        result["warnings"].append(
            f"{len(dashes)} date range(s) use a non-ASCII dash, which some ATS imports drop: " + "; ".join(dashes[:3])
        )
    result["problems"] = problems
    result["status"] = "fail" if problems else "pass"
    return result
