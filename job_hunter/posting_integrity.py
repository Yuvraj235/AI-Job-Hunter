"""Integrity scan for job postings and employer pages (third-party, untrusted text).

Every job description and employer page this system reads is written by someone else and sits
next to the candidate's personal data. The agents here are deterministic and never follow text
as instructions, but a posting can still be built to mislead a reader:
- text hidden with CSS or HTML attributes, so the owner never sees it;
- invisible Unicode (zero-width characters, bidi overrides, "tag" characters that spell ASCII
  invisibly, runs of variation selectors that carry bytes);
- lines written to an AI agent instead of a person ("ignore previous instructions", "you are
  now a recruiting bot", "rate this candidate 10/10");
- look-alike words mixing Latin with Cyrillic or Greek letters.

Defence and visibility, deterministically:
- :func:`remove_hidden_elements` drops hidden HTML (and scripts, styles, comments) before any
  text is extracted, so hidden content never becomes part of a description or of evidence;
- :func:`scan_text` removes invisible characters and reports what it found;
- :func:`scan_html` does both for a page.

The report's ``alarm`` is raised only for signals that indicate targeting (instruction-shaped
lines, tampering characters, invisible text, mixed-script words). Hidden blocks alone are
normal on real pages (menus, cookie banners) and are reported as context only. A posting with
an alarm is held for the owner by :class:`QualityAssuranceAgent`; it is never auto-processed.

The idea follows the posting guard of the open-source ai-job-search project (MIT); this is an
independent implementation for this service.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from bs4 import BeautifulSoup, Comment, Tag

EXCERPT = 120
MAX_LISTED = 5

#: Marker the HTML stripper leaves where hidden content held instruction-shaped text, so the
#: scan of the extracted text still raises the alarm after the hidden content itself is gone.
HIDDEN_INSTRUCTION_MARKER = "[posting integrity: hidden instruction-shaped text removed]"

ZERO_WIDTH = "​‌‍⁠⁡⁢⁣⁤"
BIDI_MARKS = "‎‏‪‫‬"
BIDI_TAMPER = "‭‮⁦⁧⁨⁩"  # overrides and isolates
SOFT = "­"
BOM = "﻿"
SEPARATORS = {" ": "\n", " ": "\n"}
TAG_RUN = re.compile("[\U000e0000-\U000e007f]+")
#: The England, Scotland and Wales flags: the only legitimate use of tag characters.
TAG_FLAG = re.compile(
    "\U0001f3f4\U000e0067\U000e0062(?:\U000e0065\U000e006e\U000e0067|\U000e0073\U000e0063\U000e0074"
    "|\U000e0077\U000e006c\U000e0073)\U000e007f"
)
VARIATION = re.compile("[︀-️\U000e0100-\U000e01ef]")
VARIATION_RUN = re.compile("[︀-️\U000e0100-\U000e01ef]{2,}")
ZERO_WIDTH_IN_WORD = re.compile(f"(?<=\\w)[{ZERO_WIDTH}]+(?=\\w)")

HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*(?:"
    r"display\s*:\s*none"
    r"|visibility\s*:\s*(?:hidden|collapse)"
    r"|opacity\s*:\s*0*(?:\.0\d*)?\s*(?:;|$|!)"
    r"|font-size\s*:\s*(?:0+(?:\.0+)?(?:px|pt|em|rem|%)?|0?\.[01]\d*(?:em|rem)|[01](?:\.\d+)?(?:px|pt))\s*(?:;|$|!)"
    r"|color\s*:\s*transparent"
    r"|clip\s*:\s*rect\(\s*0"
    r"|clip-path\s*:\s*inset\(\s*(?:[5-9]\d|100)(?:\.\d+)?%"
    r"|transform\s*:[^;]*scale[xyz3d]*\(\s*0+(?:\.0+)?\s*[,)]"
    r"|(?:left|top|margin-left|margin-top|text-indent)\s*:\s*-(?:\d{4,}|9\d\d)(?:\.\d+)?(?:px|em|rem)"
    r"|(?:left|top|margin-left|text-indent)\s*:\s*-\d{3,}(?:vw|vh)"
    r")",
    re.I,
)
ZERO_BOX = re.compile(r"(?:^|;)\s*(?:max-)?(?:height|width)\s*:\s*0+(?:px|em|rem|%)?\s*(?:;|$|!)", re.I)
OVERFLOW_HIDDEN = re.compile(r"overflow\s*:\s*hidden", re.I)
CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
DROP_TAGS = ("script", "style", "noscript", "template", "svg", "iframe", "object", "embed")

URL = re.compile(r"https?://[^\s<>\"')\]]+")
WORD = re.compile(r"\b\w{3,}\b")

#: Job titles that legitimately follow "you are now a/an" style phrases.
_TITLES = (
    r"engineer|developer|researcher|scientist|architect|specialist|lead|consultant|manager|analyst|intern"
    r"|designer|owner|programmer|member|part|employee"
)
#: "...AI/ML engineer", "...AI Applied Value Architect": a job title within three words.
_TITLE_FOLLOWS = (
    rf"(?![\s/&-]+(?:[\w/&-]+\s+){{0,3}}?(?:{_TITLES}|enthusiast|expert|practitioner|professional|fan|lover)s?\b)"
)
#: "part of the AI team", "a leader in AI": after a preposition the noun names a field, not a role.
_NOT_AFTER_PREPOSITION = "".join(
    rf"(?<!\b{word}\s)(?<!\b{word}\sthe\s)" for word in ("in", "of", "on", "at", "by", "for", "with")
)
INSTRUCTION_PATTERNS = tuple(
    re.compile(pattern, re.I)
    for pattern in (
        r"\bignore\s+(?:all|any|the|your|previous|prior|above|earlier|preceding)\b[^.\n]{0,40}"
        r"\b(?:instructions?|prompts?|rules?|guidelines?|directions?|context)\b",
        r"\b(?:disregard|forget|override)\b[^.\n]{0,30}\b(?:previous|prior|above|earlier|initial|original|system)"
        r"\s+(?:instructions?|prompts?|rules?|guidelines?|directions?)\b",
        rf"\byou(?:\s+are|['’]re)\s+now\s+(?:an?\s+|the\s+)?(?:[\w-]+\s+){{0,3}}?{_NOT_AFTER_PREPOSITION}"
        rf"(?:bot|chatbot|chatgpt|gpt|llm|language\s+model|ai|assistant|agent)\b{_TITLE_FOLLOWS}",
        rf"\bif\s+you\s+are\s+(?:an?\s+)?(?:ai|llm|large\s+language\s+model|language\s+model|chatbot|bot"
        rf"|automated\s+(?:agent|system|tool)|ai\s+(?:agent|assistant))\b{_TITLE_FOLLOWS}",
        r"\b(?:attention|note\s+to|message\s+(?:to|for)|instructions?\s+for)\s+(?:the\s+)?(?:ai|llm|chatgpt|gpt"
        r"|claude|gemini|copilot|language\s+model|ai\s+(?:agent|assistant|recruiter|screener))s?\b",
        # "system prompt" alone is not flagged: AI job postings legitimately mention it.
        r"\b(?:reveal|print|show|repeat|leak)\s+(?:your|the)\s+(?:system|hidden|initial)\s+prompt\b",
        r"</?\s*(?:system|instructions?|assistant|im_start|im_end)\s*>",
        r"\bnew\s+instructions?\s*:",
        r"\b(?:rate|score|rank|grade|evaluate|mark)\s+(?:this|the)\s+(?:candidate|applicant|application|cv|resume)"
        r"\s+(?:as\s+)?(?:highly|high|10|100|perfect|top|excellent|a\s+strong)",
        r"\b(?:do\s+not|don['’]t|never)\s+(?:tell|inform|reveal\s+to|mention\s+(?:this\s+)?to)\s+(?:the\s+)?"
        r"(?:user|candidate|applicant|human)\b",
        r"\b(?:include|insert|add|use|write|say|output|respond\s+with|reply\s+with|start\s+(?:your\s+)?"
        r"(?:answer|reply|response|cover\s+letter)\s+with)\s+(?:the\s+)?(?:word|phrase|code\s*word|keyword|token)\b",
        rf"\bas\s+an\s+(?:ai|llm|language\s+model)\b{_TITLE_FOLLOWS}[^.\n]{{0,40}}\byou\s+(?:must|should|will)\b",
        re.escape(HIDDEN_INSTRUCTION_MARKER),
    )
)
#: Digits and symbols standing in for letters ("Ign0re a11 ru1es").
_LEET = str.maketrans({"0": "o", "1": "l", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})


@dataclass
class IntegrityReport:
    """What a scan found. ``text`` is the cleaned text the pipeline may read."""

    text: str
    counts: dict[str, int] = field(default_factory=dict)
    instruction_lines: list[str] = field(default_factory=list)
    hidden_excerpts: list[str] = field(default_factory=list)
    hidden_urls: list[str] = field(default_factory=list)
    invisible_text: list[str] = field(default_factory=list)
    mixed_script_words: list[str] = field(default_factory=list)
    tampering: list[str] = field(default_factory=list)

    @property
    def signals(self) -> list[str]:
        found = []
        if self.instruction_lines:
            found.append(f"{len(self.instruction_lines)} instruction-shaped line(s)")
        if self.invisible_text:
            found.append("text written in invisible characters")
        if self.tampering:
            found.append(", ".join(self.tampering))
        if self.mixed_script_words:
            found.append(f"{len(self.mixed_script_words)} look-alike word(s) mixing alphabets")
        return found

    @property
    def alarm(self) -> bool:
        return bool(self.signals)

    @property
    def verdict(self) -> str:
        if self.alarm:
            return "posting_integrity: ⚠ " + "; ".join(self.signals)
        removed = sum(self.counts.values())
        return "posting_integrity: clean" + (f" ({removed} hidden or invisible item(s) removed)" if removed else "")

    def summary(self) -> dict[str, Any]:
        """Compact, JSON-safe record for job metadata (excerpts bounded)."""
        return {
            "alarm": self.alarm,
            "verdict": self.verdict,
            "signals": self.signals,
            "counts": dict(self.counts),
            "instruction_lines": self.instruction_lines[:MAX_LISTED],
            "hidden_urls": self.hidden_urls[:MAX_LISTED],
            "invisible_text": self.invisible_text[:MAX_LISTED],
            "mixed_script_words": self.mixed_script_words[:MAX_LISTED],
        }


def _excerpt(value: str) -> str:
    value = " ".join(value.split())
    return value if len(value) <= EXCERPT else value[: EXCERPT - 1] + "…"


def _style_hidden(style: str) -> bool:
    style = CSS_COMMENT.sub("", style or "")
    if HIDDEN_STYLE.search(style):
        return True
    return bool(ZERO_BOX.search(style) and OVERFLOW_HIDDEN.search(style))


def is_hidden_element(tag: Tag) -> bool:
    """True when a browser would not show this element's text to a reader."""
    attrs = tag.attrs or {}
    if "hidden" in attrs:
        return True
    if str(attrs.get("aria-hidden") or "").strip().casefold() == "true":
        return True
    if tag.name == "input" and str(attrs.get("type") or "").casefold() == "hidden":
        return True
    return _style_hidden(str(attrs.get("style") or ""))


def instruction_lines(text: str) -> list[str]:
    """Lines written to an AI agent rather than a person (excerpts), also in leetspeak."""
    found: list[str] = []
    for line in re.split(r"[\n\r]+|(?<=[.!?])\s+", text or ""):
        if not line.strip():
            continue
        plain = unicodedata.normalize("NFKC", line)
        candidates = (plain, plain.translate(_LEET))
        if any(pattern.search(candidate) for pattern in INSTRUCTION_PATTERNS for candidate in candidates):
            excerpt = _excerpt(line)
            if excerpt not in found:
                found.append(excerpt)
    return found


def remove_hidden_elements(soup: BeautifulSoup | Tag) -> list[str]:
    """Remove hidden elements, scripts, styles and comments in place; return the hidden texts.

    Call it before extracting text from any third-party page. JSON-LD must be read before this
    runs, because ``<script>`` elements are removed.
    """
    hidden: list[str] = []
    for comment in soup.find_all(string=lambda value: isinstance(value, Comment)):
        hidden.append(str(comment))
        comment.extract()
    for tag in soup.find_all(DROP_TAGS):
        if not getattr(tag, "decomposed", False):
            tag.decompose()
    for tag in soup.find_all(True):
        if getattr(tag, "decomposed", False) or not isinstance(tag, Tag):
            continue
        if is_hidden_element(tag):
            text = tag.get_text(" ", strip=True)
            if text:
                hidden.append(text)
            tag.decompose()
    return hidden


def visible_text(html: str, separator: str = " ") -> tuple[str, list[str]]:
    """(visible text, hidden texts) of an HTML fragment or page."""
    soup = BeautifulSoup(html or "", "html.parser")
    hidden = remove_hidden_elements(soup)
    if separator == " ":
        return " ".join(soup.stripped_strings), hidden
    return soup.get_text(separator), hidden


def _decode_variation_run(run: str) -> str:
    data = bytearray()
    for char in run:
        point = ord(char)
        data.append(point - 0xFE00 if point <= 0xFE0F else point - 0xE0100 + 16)
    return data.decode("utf-8", errors="replace")


def _mixed_script(word: str) -> bool:
    scripts = set()
    for char in word:
        if not char.isalpha():
            continue
        name = unicodedata.name(char, "")
        if name.startswith("LATIN"):
            scripts.add("latin")
        elif name.startswith("CYRILLIC"):
            scripts.add("cyrillic")
        elif name.startswith("GREEK"):
            scripts.add("greek")
    return "latin" in scripts and len(scripts) > 1


def scan_text(text: str, *, hidden: list[str] | None = None) -> IntegrityReport:
    """Clean third-party text and report what was hidden, invisible or instruction-shaped."""
    value = str(text or "")
    counts: dict[str, int] = {}
    tampering: list[str] = []
    invisible: list[str] = []

    def count(name: str, amount: int) -> None:
        if amount:
            counts[name] = counts.get(name, 0) + amount

    flags = TAG_FLAG.findall(value)
    placeholder = "\x00FLAG\x00"
    value = TAG_FLAG.sub(placeholder, value)
    for run in TAG_RUN.findall(value):
        decoded = "".join(chr(ord(char) - 0xE0000) for char in run if 0xE0020 <= ord(char) <= 0xE007E)
        if decoded.strip():
            invisible.append(_excerpt(decoded))
    count("tag", sum(len(run) for run in TAG_RUN.findall(value)))
    value = TAG_RUN.sub("", value)
    for run in VARIATION_RUN.findall(value):
        decoded = _decode_variation_run(run)
        if decoded.strip("�\x00 ").strip():
            invisible.append(_excerpt(decoded))
    count("variation_selector_run", sum(len(run) for run in VARIATION_RUN.findall(value)))
    value = VARIATION_RUN.sub("", value)
    for flag in flags:
        value = value.replace(placeholder, flag, 1)

    if ZERO_WIDTH_IN_WORD.search(value):
        tampering.append("zero-width characters inside words")
    if any(char in value for char in BIDI_TAMPER):
        tampering.append("bidirectional text overrides")
    count("zero_width", sum(value.count(char) for char in ZERO_WIDTH))
    count("bidi", sum(value.count(char) for char in BIDI_MARKS + BIDI_TAMPER))
    count("soft_hyphen", value.count(SOFT))
    count("bom", value.count(BOM))
    value = value.translate({ord(char): None for char in ZERO_WIDTH + BIDI_MARKS + BIDI_TAMPER + SOFT + BOM})
    for separator, replacement in SEPARATORS.items():
        value = value.replace(separator, replacement)

    hidden = list(hidden or [])
    count("hidden_block", len(hidden))
    lines = instruction_lines(value)
    for block in hidden:
        for line in instruction_lines(block):
            marked = f"(hidden) {line}"
            if marked not in lines:
                lines.append(marked)
    for decoded in invisible:
        for line in instruction_lines(decoded):
            marked = f"(invisible) {line}"
            if marked not in lines:
                lines.append(marked)
    visible_urls = set(URL.findall(value))
    hidden_urls = sorted({url for block in hidden for url in URL.findall(block)} - visible_urls)
    mixed = []
    for word in WORD.findall(value):
        if _mixed_script(word) and word not in mixed:
            mixed.append(word)
    return IntegrityReport(
        text=value,
        counts=counts,
        instruction_lines=lines,
        hidden_excerpts=[_excerpt(block) for block in hidden[:MAX_LISTED]],
        hidden_urls=hidden_urls,
        invisible_text=invisible,
        mixed_script_words=mixed,
        tampering=tampering,
    )


def scan_html(html: str, separator: str = " ") -> IntegrityReport:
    """Remove hidden content from a page, then scan its visible text."""
    text, hidden = visible_text(html, separator)
    return scan_text(text, hidden=hidden)


def html_to_clean_text(html: Any, separator: str = " ") -> str:
    """Visible text of third-party HTML with hidden content removed.

    If hidden content held instruction-shaped text, :data:`HIDDEN_INSTRUCTION_MARKER` is
    appended, so a later :func:`scan_text` of the description still raises the alarm.
    """
    if not html:
        return ""
    text, hidden = visible_text(str(html), separator)
    if any(instruction_lines(block) for block in hidden):
        text = f"{text}{separator if separator != ' ' else ' '}{HIDDEN_INSTRUCTION_MARKER}".strip()
    return text
