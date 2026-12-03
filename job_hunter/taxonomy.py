"""Deterministic vocabularies for role relevance, skills, seniority and experience."""

from __future__ import annotations

import re
from typing import Any

# Target titles from the candidate brief. Matching is on the job title only.
TARGET_TITLE_PATTERNS = (
    r"\bai\b.*\bengineer",
    r"\bartificial intelligence\b.*\bengineer",
    r"\bmachine learning\b.*\b(?:engineer|developer)",
    r"\bml\b.*\bengineer",
    r"\bmlops\b",
    r"\bllm\b",
    r"\bgenerative ai\b|\bgen ?ai\b",
    r"\bagentic\b|\bai agents?\b",
    r"\bnlp\b|\bnatural language\b",
    r"\bcomputer vision\b|\bvision engineer\b|\bcv engineer\b",
    r"\brag\b",
    r"\bapplied (?:ai|ml|scientist)\b",
    r"\bai research(?:er| engineer)?\b|\bresearch engineer\b.*\b(?:ai|ml|llm)",
    r"\b(?:ai|ml|llm|model) (?:evaluation|quality|qa|safety)\b|\bevals?\b",
    r"\bai automation\b",
    r"\b(?:healthcare|medical|clinical) (?:ai|ml)\b",
    r"\bdata scientist\b",
    r"\bdeep learning\b",
    r"\bprompt engineer\b",
    r"\bai (?:developer|specialist)\b",
)
TARGET_TITLE_RE = re.compile("|".join(f"(?:{item})" for item in TARGET_TITLE_PATTERNS), re.I)
AI_DESCRIPTION_RE = re.compile(
    r"\b(?:machine learning|deep learning|llms?|large language models?|rag|retrieval[- ]augmented|"
    r"nlp|natural language processing|computer vision|pytorch|tensorflow|hugging ?face|langchain|"
    r"ai agents?|agentic|generative ai|mlops|model (?:training|evaluation|serving)|transformers?)\b",
    re.I,
)
# Titles that are clearly outside the candidate's documented scope even when the
# description mentions AI (e.g. sales for an AI product).
NON_TARGET_TITLE_RE = re.compile(
    r"\b(?:sales|account executive|account manager|recruiter|talent acquisition|marketing|"
    r"customer success|support (?:specialist|agent)|designer|copywriter|bookkeeper|accountant|"
    r"lawyer|attorney|nurse|physician|teacher|driver|warehouse|cashier|receptionist|"
    r"business development|sdr|bdr|paralegal|legal counsel|hr (?:manager|generalist)|"
    r"office manager|executive assistant|social media|linguist(?:ic)?|bilingual|translator|"
    r"transcription|annotator|data label(?:l)?er|content writer|tutor)\b",
    re.I,
)
ADJACENT_TITLE_RE = re.compile(
    r"\b(?:software engineer|backend engineer|back-end engineer|full[- ]?stack|python developer|"
    r"data engineer|platform engineer|qa engineer|test automation|sdet|quality engineer|"
    r"research engineer|developer)\b",
    re.I,
)

SENIORITY_LEVELS = (
    ("principal", re.compile(r"\b(?:principal|distinguished|fellow)\b", re.I)),
    ("director", re.compile(r"\b(?:director|vp|vice president|head of|chief|cto|cio)\b", re.I)),
    ("staff", re.compile(r"\bstaff\b", re.I)),
    ("lead", re.compile(r"\b(?:lead|tech lead|team lead|manager)\b", re.I)),
    ("senior", re.compile(r"\b(?:senior|sr\.?|snr)\b|\b(?:iii|iv)\b", re.I)),
    ("intern", re.compile(r"\b(?:intern|internship|trainee|apprentice)\b", re.I)),
    ("junior", re.compile(r"\b(?:junior|jr\.?|entry[- ]level|graduate|new grad|associate|early[- ]career|fresher)\b", re.I)),
    ("mid", re.compile(r"\b(?:mid[- ]level|intermediate|ii)\b", re.I)),
)
YEARS_RE = re.compile(
    r"(?:(?:at least|minimum(?: of)?|min\.?|over|more than)\s+)?"
    r"(\d{1,2})\s*(?:\+|plus)?\s*(?:-|–|to)?\s*(\d{1,2})?\s*\+?\s*"
    r"(?:years?|yrs?)(?:\s+of)?(?:\s+(?:professional|industry|relevant|hands[- ]on|work|commercial|"
    r"practical))?(?:\s+experience|\s+exp\b|\s+working|\s+in\b|\s+building|\s+of\b)",
    re.I,
)
PHD_REQUIRED_RE = re.compile(
    r"\b(?:ph\.?d\.?|doctorate)\b[^.\n]{0,60}\b(?:required|is required|must|mandatory)\b|"
    r"\b(?:requires?|must have)\b[^.\n]{0,30}\b(?:ph\.?d\.?|doctorate)\b",
    re.I,
)
CLEARANCE_RE = re.compile(
    r"\b(?:security clearance|secret clearance|ts/sci|top secret|active clearance|sc clearance|"
    r"dv clearance|us citizens? only|must be a us citizen)\b",
    re.I,
)
NON_ENGLISH_LANGUAGE_REQUIRED_RE = re.compile(
    r"\b(?:fluent|fluency|native|proficient|proficiency|business[- ]level|c1|c2)\b[^.\n]{0,40}\b"
    r"(german|french|spanish|dutch|japanese|korean|mandarin|chinese|portuguese|italian|polish|"
    r"swedish|norwegian|danish|finnish|hebrew|arabic|turkish|russian|czech)\b|"
    r"\b(german|french|spanish|dutch|japanese|korean|mandarin|chinese|portuguese|italian|polish|"
    r"swedish|norwegian|danish|finnish|hebrew|arabic|turkish|russian|czech)\b[^.\n]{0,25}\b"
    r"(?:required|is a must|mandatory|fluent|fluency|native)\b",
    re.I,
)

# Canonical technology vocabulary with aliases. Keys are display names.
TECH_ALIASES: dict[str, tuple[str, ...]] = {
    "Python": ("python",),
    "C++": ("c\\+\\+", "cpp"),
    "C#": ("c#",),
    "Go": ("golang", "go"),
    "SQL": ("sql",),
    "JavaScript": ("javascript", "js"),
    "TypeScript": ("typescript", "ts"),
    "Java": ("java",),
    "Rust": ("rust",),
    "Ruby": ("ruby", "ruby on rails", "rails"),
    "PHP": ("php", "laravel"),
    "Elixir": ("elixir",),
    "Kotlin": ("kotlin",),
    "Swift": ("swift",),
    "Scala": ("scala",),
    "R": ("r",),
    "PyTorch": ("pytorch", "torch"),
    "TensorFlow": ("tensorflow",),
    "Keras": ("keras",),
    "JAX": ("jax",),
    "scikit-learn": ("scikit-learn", "sklearn", "scikit learn"),
    "Hugging Face": ("hugging ?face", "transformers library", "huggingface"),
    "XGBoost": ("xgboost",),
    "LightGBM": ("lightgbm",),
    "SHAP": ("shap",),
    "OpenCV": ("opencv",),
    "YOLO": ("yolo(?:v\\d+)?",),
    "LangChain": ("langchain",),
    "LangGraph": ("langgraph",),
    "LlamaIndex": ("llamaindex", "llama index"),
    "RAG": ("rag", "retrieval[- ]augmented generation", "retrieval augmented"),
    "LLM": ("llms?", "large language models?"),
    "Multi-agent systems": ("multi[- ]agent", "agentic", "ai agents?", "autonomous agents?"),
    "Prompt engineering": ("prompt engineering", "prompting"),
    "Fine-tuning": ("fine[- ]tun(?:e|ing)", "lora", "peft", "qlora"),
    "Vector databases": ("vector (?:db|database|databases|store|search)",),
    "FAISS": ("faiss",),
    "Pinecone": ("pinecone",),
    "ChromaDB": ("chroma(?:db)?",),
    "Weaviate": ("weaviate",),
    "pgvector": ("pgvector",),
    "OpenAI API": ("openai(?: api)?", "gpt-4o?", "gpt-?[345]"),
    "Ollama": ("ollama",),
    "Groq": ("groq",),
    "NLP": ("nlp", "natural language processing"),
    "Clinical NLP": ("clinical nlp", "medical nlp", "healthcare nlp"),
    "Computer vision": ("computer vision", "image (?:classification|segmentation)", "object detection"),
    "OCR": ("ocr", "optical character recognition"),
    "Medical imaging": ("medical imaging", "radiology", "endoscopy", "histopathology"),
    "Deep learning": ("deep learning", "neural networks?", "cnns?", "transformer models?"),
    "MLOps": ("mlops", "ml ops", "model deployment", "model serving"),
    "MLflow": ("mlflow",),
    "Airflow": ("airflow",),
    "Kubeflow": ("kubeflow",),
    "Docker": ("docker", "containers?"),
    "Kubernetes": ("kubernetes", "k8s"),
    "CI/CD": ("ci/cd", "ci ?cd", "continuous integration"),
    "FastAPI": ("fastapi",),
    "Flask": ("flask",),
    "Django": ("django",),
    "React": ("react(?:\\.js|js)?",),
    "Node.js": ("node(?:\\.js|js)?",),
    "AWS": ("aws", "amazon web services", "sagemaker"),
    "GCP": ("gcp", "google cloud", "vertex ai"),
    "Azure": ("azure",),
    "PostgreSQL": ("postgres(?:ql)?",),
    "MongoDB": ("mongodb", "mongo"),
    "Kafka": ("kafka",),
    "Spark": ("spark", "pyspark"),
    "Databricks": ("databricks",),
    "Snowflake": ("snowflake",),
    "Terraform": ("terraform",),
    "Playwright": ("playwright",),
    "pytest": ("pytest",),
    "RAGAS": ("ragas",),
    "DeepEval": ("deepeval",),
    "LLM evaluation": ("llm evaluation", "evals?", "model evaluation", "evaluation framework"),
    "Git": ("git", "github", "gitlab"),
    "Jira": ("jira",),
    "Statistics": ("statistics", "statistical"),
}
_ALIAS_RE: dict[str, re.Pattern[str]] = {
    name: re.compile(r"(?<![a-z0-9+#])(?:" + "|".join(aliases) + r")(?![a-z0-9+#])", re.I)
    for name, aliases in TECH_ALIASES.items()
}
# Aliases that are too ambiguous to infer from prose; only counted in explicit lists.
_AMBIGUOUS = {"Go", "R", "JavaScript", "TypeScript", "Docker", "Git", "Statistics"}

REQUIRED_HEADINGS = re.compile(
    r"(?:requirements|qualifications|what you(?:'ll)? (?:need|bring)|you have|must[- ]haves?|"
    r"minimum qualifications|required skills|who you are|about you|what we(?:'re| are) looking for)",
    re.I,
)
PREFERRED_HEADINGS = re.compile(
    r"(?:nice[- ]to[- ]haves?|preferred|bonus(?: points)?|plus(?:es)?|good to have|desirable|"
    r"preferred qualifications|it would be great if)",
    re.I,
)


def detect_tech(text: str) -> set[str]:
    found: set[str] = set()
    for name, pattern in _ALIAS_RE.items():
        if name in _AMBIGUOUS and name not in {"Docker", "Git"}:
            # Require list-like context ("Go," "R," "TypeScript/") to avoid prose false hits.
            for match in pattern.finditer(text):
                window = text[max(0, match.start() - 2) : match.end() + 2]
                if re.search(r"[,/()•|]", window) or name in {"TypeScript", "JavaScript"}:
                    found.add(name)
                    break
            continue
        if pattern.search(text):
            found.add(name)
    return found


def split_requirements(description: str) -> tuple[str, str]:
    """Split a job description into (required, preferred) text using common headings."""
    text = description or ""
    preferred_match = PREFERRED_HEADINGS.search(text)
    if not preferred_match:
        return text, ""
    # Keep everything before the preferred heading as required/body.
    return text[: preferred_match.start()], text[preferred_match.start() :]


def candidate_tech(profile: dict[str, Any]) -> set[str]:
    """Technologies evidenced in the imported CV (skills, experience, projects)."""
    pieces: list[str] = []
    pieces.extend(str(skill) for skill in profile.get("skills") or [])
    for group in (profile.get("skill_groups") or {}).values():
        pieces.extend(str(item) for item in group)
    for entry in profile.get("experience") or []:
        pieces.append(str(entry.get("title", "")))
        pieces.extend(str(item) for item in entry.get("bullets", []))
    pieces.extend(str(item) for item in profile.get("projects") or [])
    pieces.append(str(profile.get("summary") or ""))
    text = " , ".join(pieces)
    found = detect_tech(text)
    # Explicit skill list entries count even for ambiguous names (e.g. "Go", "TypeScript").
    for skill in profile.get("skills") or []:
        normalized = str(skill).strip().casefold()
        for name, aliases in TECH_ALIASES.items():
            if any(re.fullmatch(alias, normalized, re.I) for alias in aliases):
                found.add(name)
    return found


def candidate_years(profile: dict[str, Any]) -> float | None:
    """Years of experience as stated in the CV summary (never inferred upward)."""
    summary = str(profile.get("summary") or "")
    match = re.search(r"(\d{1,2}(?:\.\d)?)\+?\s*(?:years?|yrs?)", summary, re.I)
    if match:
        return float(match.group(1))
    return None


def required_years(text: str) -> int | None:
    """Largest lower bound (legacy scoring input). Use ``required_experience`` for gates."""
    parsed = required_experience(text)
    if not parsed["mentions"]:
        return None
    return int(parsed["lower"])


# --------------------------------------------------------------------------------------
# Range-aware experience parsing (P0 audit: keep both bounds, never drop a 0 lower bound).
# --------------------------------------------------------------------------------------
_WORD_NUMBERS = {
    "zero": 0, "one": 1, "a": 1, "an": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15,
    "twenty": 20,
}
_NUM = r"(\d{1,2}(?:\.\d)?|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty)"
_UNIT = r"(years?|yrs?|months?)\b"
_DASH = r"\s*(?:-|–|—|to)\s*"
EXPERIENCE_CONTEXT_RE = re.compile(
    r"\b(?:experience|experienced|exp\b|professional|industry|working|work(?:ed)?|hands[- ]on|"
    r"track record|background|building|developing|shipping|in (?:a |an )?(?:similar|related|relevant)|"
    r"post[- ]?(?:graduation|graduate)|as an? |in (?:software|ml|ai|machine learning|data|engineering|"
    r"python|production|industry))",
    re.I,
)
# Sentences about company age, contract length, vesting or leave are not experience requirements.
NOT_EXPERIENCE_RE = re.compile(
    r"\b(?:founded|in business|company is|we(?:'ve| have) been|since \d{4}|vesting|vest|cliff|"
    r"contract (?:length|duration|term)|(?:\d+|six|twelve)[- ]month contract|"
    r"parental leave|maternity|paternity|warranty|anniversary|old\b)",
    re.I,
)
EXPERIENCE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("range", re.compile(rf"\bbetween\s+{_NUM}\s+and\s+{_NUM}\s*\+?\s*{_UNIT}", re.I)),
    ("range", re.compile(rf"\b{_NUM}{_DASH}{_NUM}\s*\+?\s*{_UNIT}", re.I)),
    (
        "upper",
        re.compile(
            rf"\b(up\s*to|upto|maximum(?:\s+of)?|max\.?|no more than|not more than|at most|"
            rf"less than|under|below|fewer than)\s+{_NUM}\s*\+?\s*{_UNIT}",
            re.I,
        ),
    ),
    (
        "lower",
        re.compile(
            rf"\b(at least|at minimum|minimum(?:\s+of)?|min\.?|over|more than|greater than|in excess of)\s+"
            rf"{_NUM}\s*\+?\s*{_UNIT}",
            re.I,
        ),
    ),
    ("plus", re.compile(rf"\b{_NUM}\s*(?:\+|plus)\s*{_UNIT}", re.I)),
    ("or_more", re.compile(rf"\b{_NUM}\s*{_UNIT}\s*(?:\+|or more|and above|or above|or greater|minimum)", re.I)),
    ("exact", re.compile(rf"\b{_NUM}\s*{_UNIT}", re.I)),
    ("a_unit", re.compile(r"\b(?:a|an)\s+(year|month)\b(?=[^.;]{0,40}\bexperience\b)", re.I)),
)
AMBIGUOUS_EXPERIENCE_RE = re.compile(
    r"\b(?:several|many|multiple|a few|a couple of|a number of|some|significant|substantial|"
    r"considerable|extensive|proven|solid|deep|strong|seasoned|demonstrable|prior professional)\s+"
    r"(?:\w+\s+){0,2}?(?:years?|experience)\b|"
    r"\byears of (?:\w+\s+){0,3}?experience\b|\bexperienced (?:engineer|developer|professional|hire)\b",
    re.I,
)


def _number(token: str) -> float:
    token = token.casefold()
    return float(_WORD_NUMBERS[token]) if token in _WORD_NUMBERS else float(token)


def _years(value: float, unit: str) -> float:
    return round(value / 12.0, 2) if unit.casefold().startswith("month") else value


def required_experience(text: str) -> dict[str, Any]:
    """Parse every experience requirement, keeping lower and upper bounds.

    Returns ``{"lower", "upper", "required", "open_ended", "ambiguous", "ambiguous_quotes",
    "mentions"}``. ``required`` is the most a posting asks for: the upper bound of a closed
    range ("1-2 years" -> 2, "up to 1 year" -> 1, "0-1 years" -> 1) or the lower bound of an
    open requirement ("2+ years" / "minimum 2 years" -> 2; "more than 1 year" -> 1.5). With
    several mentions the strictest one wins, so a junior phrase cannot hide "3+ years".
    """
    mentions: list[dict[str, Any]] = []
    ambiguous_quotes: list[str] = []
    for sentence in re.split(r"(?<=[.!?;])\s+|\n+|•", text or ""):
        sentence = sentence.strip()
        if not sentence or NOT_EXPERIENCE_RE.search(sentence):
            continue
        has_context = bool(EXPERIENCE_CONTEXT_RE.search(sentence))
        taken: list[tuple[int, int]] = []
        found_number = False
        for kind, pattern in EXPERIENCE_PATTERNS:
            for match in pattern.finditer(sentence):
                if any(match.start() < end and start < match.end() for start, end in taken):
                    continue
                groups = [group for group in match.groups() if group is not None]
                unit = groups[-1]
                if kind == "a_unit":
                    groups = ["1", unit]
                if not has_context and (len(sentence) > 60 or (kind in {"exact", "range"} and len(sentence) > 40)):
                    continue
                if kind in {"upper", "lower"}:
                    qualifier, number = groups[0].casefold(), groups[1]
                    value = _years(_number(number), unit)
                else:
                    qualifier = ""
                    value = _years(_number(groups[0]), unit)
                if kind == "range":
                    low = value
                    high = _years(_number(groups[1]), unit)
                    lower, upper = min(low, high), max(low, high)
                elif kind == "upper":
                    exclusive = qualifier in {"less than", "under", "below", "fewer than"}
                    lower, upper = 0.0, (max(value - 0.5, 0.0) if exclusive else value)
                elif kind == "lower":
                    exclusive = qualifier in {"over", "more than", "greater than", "in excess of"}
                    lower, upper = (value + 0.5 if exclusive else value), None
                elif kind in {"plus", "or_more"}:
                    lower, upper = value, None
                else:
                    lower, upper = value, value
                if lower > 25:
                    continue
                taken.append((match.start(), match.end()))
                found_number = True
                mentions.append(
                    {
                        "kind": kind,
                        "lower": lower,
                        "upper": upper,
                        "required": upper if upper is not None else lower,
                        "quote": sentence[:240],
                    }
                )
        if not found_number and AMBIGUOUS_EXPERIENCE_RE.search(sentence):
            ambiguous_quotes.append(sentence[:240])
    if mentions:
        lower = max(item["lower"] for item in mentions)
        uppers = [item["upper"] for item in mentions]
        upper = None if any(value is None for value in uppers) else max(value for value in uppers if value is not None)
        required = max(float(item["required"]) for item in mentions)
    else:
        lower = upper = required = None
    return {
        "lower": lower,
        "upper": upper,
        "required": required,
        "open_ended": bool(mentions) and upper is None,
        "ambiguous": bool(ambiguous_quotes) and not mentions,
        "ambiguous_quotes": ambiguous_quotes[:5],
        "mentions": mentions,
    }


# Seniority wording beyond entry level, including levelled titles ("Engineer II", "SWE 3").
TITLE_LEVEL_RE = re.compile(
    r"\b(?:engineer|developer|scientist|swe|sde|mle|analyst|researcher)\s*[-,]?\s*(ii|2|iii|3|iv|4|v|5)\b"
    r"|\b(?:level|lvl|grade)\s*([2-9])\b|\bL([3-9])\b",
    re.I,
)
NON_ENTRY_TITLE_RE = re.compile(
    r"\b(?:mid|mid[- ]level|midlevel|mid[- ]senior|intermediate|experienced|senior|sr\.?|snr|"
    r"lead|leader|tech lead|team lead|staff|principal|distinguished|fellow|architect|manager|"
    r"director|head of|vp|vice president|chief)\b",
    re.I,
)
ENTRY_TITLE_RE = re.compile(
    r"\b(?:junior|jr\.?|entry[- ]level|graduate|new grad|early[- ]career|fresher|associate|"
    r"engineer i|level 1|l1|apprentice|trainee|intern|internship)\b",
    re.I,
)
DESCRIPTION_SENIORITY_RE = re.compile(
    r"\b(?:this is an?|we(?:'re| are) (?:looking|hiring|searching) for an?|seeking an?|"
    r"you(?:'ll| will) (?:be|join as) an?|as an?|hire an?|role is an?|position is an?)\s+"
    r"(?:highly\s+|very\s+)?(senior|staff|principal|lead|mid[- ]level|experienced|seasoned)\b"
    r"|\b(senior|staff|principal|mid)[- ]level (?:role|position|engineer|hire|candidate)\b",
    re.I,
)


def seniority_assessment(title: str, description: str = "") -> dict[str, Any]:
    """Seniority from the title first, then explicit description wording and experience.

    Returns ``{"level", "title_level", "non_entry_markers", "entry_markers",
    "description_signal", "experience"}``. Any non-entry marker in the title (mid, senior,
    lead, staff, principal, "Engineer II"...) is retained even when the title also says
    "junior", so a misleading "Junior/Senior" title cannot pass as entry level.
    """
    title = title or ""
    non_entry = [match.group(0) for match in NON_ENTRY_TITLE_RE.finditer(title)]
    highest_level_number = 0
    for match in TITLE_LEVEL_RE.finditer(title):
        token = next(group for group in match.groups() if group)
        roman = {"ii": 2, "iii": 3, "iv": 4, "v": 5}
        level_number = roman.get(token.casefold(), None) or int(token)
        if match.group(3):  # L3.. ladders: L3 is often entry level, L4+ is not.
            if level_number >= 4:
                non_entry.append(match.group(0))
                highest_level_number = max(highest_level_number, level_number - 1)
        elif level_number >= 2:
            non_entry.append(match.group(0))
            highest_level_number = max(highest_level_number, level_number)
    entry = [match.group(0) for match in ENTRY_TITLE_RE.finditer(title)]
    # "Associate Director", "Senior Associate": the non-entry word wins.
    title_level = seniority_of(title)
    description_match = DESCRIPTION_SENIORITY_RE.search(description or "")
    experience = required_experience(f"{title}\n{description}")
    if non_entry:
        level = title_level if title_level not in {"junior", "intern", "unknown", "mid"} else "mid"
        if level == "mid" and highest_level_number >= 3:
            level = "senior"
    elif title_level in {"junior", "intern"}:
        level = title_level
    elif description_match:
        word = next(group for group in description_match.groups() if group).casefold()
        level = {"experienced": "mid", "seasoned": "senior", "mid-level": "mid", "mid level": "mid"}.get(word, word)
        level = "mid" if level.startswith("mid") else level
    elif experience["required"] is not None:
        required = float(experience["required"])
        level = "junior" if required <= 1 else "mid" if required <= 3 else "senior"
    else:
        level = "unknown"
    return {
        "level": level,
        "title_level": title_level,
        "non_entry_markers": sorted(set(non_entry), key=str.casefold),
        "entry_markers": sorted(set(entry), key=str.casefold),
        "description_signal": description_match.group(0) if description_match else "",
        "experience": experience,
    }


def seniority_of(title: str, description: str = "") -> str:
    for level, pattern in SENIORITY_LEVELS:
        if pattern.search(title or ""):
            return level
    if not description:
        return "unknown"
    required = required_experience(description)["required"]
    if required is None:
        return "unknown"
    if required <= 1:
        return "junior"
    if required <= 3:
        return "mid"
    return "senior"


def role_relevance(title: str, description: str = "") -> dict[str, Any]:
    """Classify whether a listing is an AI/ML role the candidate targets."""
    title = title or ""
    if NON_TARGET_TITLE_RE.search(title) and not TARGET_TITLE_RE.search(title):
        return {"relevant": False, "tier": "non_target", "reason": "Title is outside AI/ML engineering."}
    if TARGET_TITLE_RE.search(title):
        return {"relevant": True, "tier": "target", "reason": "Title matches a target AI/ML role."}
    description_hits = len(set(m.group(0).casefold() for m in AI_DESCRIPTION_RE.finditer(description or "")))
    if ADJACENT_TITLE_RE.search(title) and description_hits >= 3:
        return {
            "relevant": True,
            "tier": "adjacent",
            "reason": f"Adjacent engineering title with {description_hits} distinct AI/ML terms in the description.",
        }
    return {"relevant": False, "tier": "unrelated", "reason": "No AI/ML title or sufficient AI/ML responsibilities."}


def non_english_language_requirement(text: str) -> str:
    match = NON_ENGLISH_LANGUAGE_REQUIRED_RE.search(text or "")
    if not match:
        return ""
    language = next((group for group in match.groups() if group), "")
    return language.capitalize()
