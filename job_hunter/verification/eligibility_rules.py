"""The verifier's own India-eligibility rules: short, conservative, stricter than the filter's.

Written separately from ``policy.classify_india_eligibility`` on purpose (a second
implementation, not a re-run). Anything these rules do not clearly understand is a hold.

- :func:`supports_india` — the quote itself names India, or an explicit worldwide/anywhere
  scope, in a sentence about who can apply or where the work is done.
- :func:`exclusions` — wording anywhere on the posting that excludes a candidate in India
  (country- or region-only hiring, work authorisation for another country, relocation). Negative
  evidence on the posting always wins over a positive quote (Codex P0-2).
- :func:`location_excludes_india` — the posting's own location field lists places without India.
"""

from __future__ import annotations

import re
import unicodedata

INDIA = re.compile(r"\bindia\b|\bindian\b", re.I)
WORLDWIDE = re.compile(
    r"\b(?:anywhere in the world|work from anywhere|from anywhere|worldwide|world-wide|globally|global remote"
    r"|remote[ ,(-]+(?:global|worldwide|anywhere))\b", re.I)
APPLY_CONTEXT = re.compile(
    r"\b(?:remote|work(?:ing)?|based|located|locations?|hire|hiring|candidates?|applicants?|apply|open to|"
    r"eligible|employ|team members?|from)\b", re.I)
#: Places other than India. Abbreviations are case-sensitive ("US", never "us" as in "join us").
_PLACES = (
    r"(?:the\s+)?(?:(?-i:US|U\.S\.A?\.?|USA|UK|U\.K\.|EU|E\.U\.|EEA|EMEA|APAC|LATAM|CET|EST|PST)|United States|America|"
    r"North America|Canada|Mexico|Latin America|United Kingdom|Britain|Ireland|Europe|European Union|Germany|"
    r"France|Spain|Portugal|Netherlands|Poland|Switzerland|Nordics?|Sweden|Norway|Denmark|Finland|Israel|"
    r"Australia|New Zealand|Asia[- ]Pacific|Singapore|Japan|Philippines|Brazil|Argentina)"
)
EXCLUSION_PATTERNS = tuple(re.compile(pattern, re.I) for pattern in (
    rf"\b{_PLACES}[- ](?:only|based only|residents only)\b",
    rf"\bonly\s+(?:open\s+to|for|hiring|accepting)?\s*(?:candidates|applicants|residents|people)?\s*"
    rf"(?:in|from|based in|located in|residing in)\s+{_PLACES}\b",
    rf"\b(?:must|need to|required to|should)\s+(?:be\s+)?(?:based|located|reside|live|residing)\s+(?:in|within)\s+"
    rf"{_PLACES}\b",
    rf"\b(?:authori[sz]ed|authori[sz]ation|eligible|right)\s+to\s+work\s+(?:in|for)\s+{_PLACES}\b",
    rf"\b(?:work|employment)\s+(?:authori[sz]ation|permit|visa)\s+(?:in|for)\s+{_PLACES}\b",
    r"\b(?:willing(?:ness)?\s+to|must|able\s+to|required\s+to)\s+relocate\b",
    r"\brelocation\s+(?:to\s+\w+\s+)?(?:is\s+)?(?:required|mandatory|expected)\b",
    r"\b(?:on[- ]?site|in[- ]office|hybrid)\b[^.\n]{0,40}\b(?:required|mandatory|days? (?:a|per) week)\b",
    rf"\bcannot\s+(?:hire|employ|consider)\b[^.\n]{{0,60}}\boutside\s+(?:of\s+)?{_PLACES}\b",
    r"\b(?:we|currently)\s+(?:do not|don't|cannot|can't)\s+(?:hire|employ)\s+(?:in|from)\s+india\b",
    r"\bexcluding\s+india\b|\bnot\s+(?:available|open)\s+(?:in|to\s+candidates\s+in)\s+india\b",
))
LOCATION_PLACE = re.compile(rf"\b{_PLACES}\b", re.I)


def normalise(text: str) -> str:
    """NFKC, typographic quotes and dashes folded, whitespace collapsed, casefolded."""
    text = unicodedata.normalize("NFKC", text or "")
    text = text.translate(str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                                         "–": "-", "—": "-", " ": " "}))
    return " ".join(text.split()).casefold()


def quote_present(quote: str, page_text: str) -> bool:
    wanted = normalise(quote)
    return len(wanted) >= 12 and wanted in normalise(page_text)


def supports_india(quote: str) -> bool:
    text = normalise(quote)
    return bool((INDIA.search(text) or WORLDWIDE.search(text)) and APPLY_CONTEXT.search(text))


def exclusions(page_text: str) -> list[str]:
    """Excluding sentences found anywhere on the posting (excerpts)."""
    text = " ".join(unicodedata.normalize("NFKC", page_text or "").split())
    found = []
    for pattern in EXCLUSION_PATTERNS:
        for match in pattern.finditer(text):
            excerpt = text[max(0, match.start() - 40): match.end() + 40].strip()
            if excerpt not in found:
                found.append(excerpt)
    return found[:5]


def location_excludes_india(location: str) -> bool:
    """A location field that names places, none of them India, and no worldwide scope."""
    text = normalise(location)
    if not text or INDIA.search(text) or WORLDWIDE.search(text):
        return False
    return bool(LOCATION_PLACE.search(location or ""))
