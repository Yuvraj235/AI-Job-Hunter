"""English-language detection shared by QA and the candidate policy gate.

Never passes from ASCII alone: a pass needs an explicit English label from the source or
enough common English function words in the description.
"""

from __future__ import annotations

import re

ENGLISH_MARKERS = {
    "the",
    "and",
    "for",
    "with",
    "you",
    "your",
    "will",
    "our",
    "we",
    "are",
    "is",
    "to",
    "of",
    "in",
    "on",
    "a",
    "an",
    "as",
    "work",
    "team",
    "experience",
    "skills",
    "role",
    "remote",
    "responsibilities",
    "requirements",
    "looking",
    "years",
    "must",
    "can",
    "have",
    "be",
    "this",
    "that",
    "from",
    "build",
    "develop",
    "software",
    "engineer",
    "company",
    "job",
    "apply",
    "about",
    "technology",
    "system",
    "candidate",
    "please",
    "what",
    "who",
    "their",
    "they",
    "has",
    "include",
    "including",
    "preferred",
    "strong",
    "knowledge",
    "working",
    "based",
    "support",
    "across",
    "using",
    "such",
    "ability",
    "design",
    "data",
    "model",
    "customer",
    "product",
    "business",
    "development",
    "required",
    "salary",
    "benefits",
    "location",
    "full",
    "time",
    "contract",
    "india",
    "worldwide",
}


def language_status(language: str, text: str) -> tuple[str, str]:
    explicit = (language or "").strip().casefold()
    if explicit in {"en", "english", "en-us", "en-gb", "english (us)", "english (uk)"}:
        return "pass", "Source explicitly labels the vacancy as English."
    if explicit and explicit not in {"unknown", "n/a", "not specified"}:
        return "reject", f"Source labels the vacancy language as {language}."
    words = re.findall(r"[a-zA-Z]{2,}", text.casefold())
    if len(words) < 12:
        return "unknown", "Not enough job-description text to confirm English."
    hits = sum(1 for word in words if word in ENGLISH_MARKERS)
    ratio = hits / len(words)
    ascii_ratio = sum(ord(ch) < 128 for ch in text) / max(len(text), 1)
    if hits >= 8 and ratio >= 0.10 and ascii_ratio >= 0.85:
        return "pass", f"English-language heuristic passed ({hits} common English markers)."
    if ascii_ratio < 0.70:
        return (
            "reject",
            "Description contains substantial non-English text and no English-language evidence.",
        )
    return "unknown", "Language could not be confidently confirmed as English."
