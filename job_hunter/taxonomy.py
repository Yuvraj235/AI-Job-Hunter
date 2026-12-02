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
    values: list[int] = []
    for match in YEARS_RE.finditer(text or ""):
        low = int(match.group(1))
        if 0 < low <= 25:
            values.append(low)
    return max(values) if values else None


def seniority_of(title: str, description: str = "") -> str:
    for level, pattern in SENIORITY_LEVELS:
        if pattern.search(title or ""):
            return level
    years = required_years(description)
    if years is None:
        return "unknown"
    if years <= 1:
        return "junior"
    if years <= 3:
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
