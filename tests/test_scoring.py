from job_hunter.scoring import DISQUALIFIER_CAP, WEIGHTS, band_for, calculate_score

PROFILE = {
    "summary": "AI Engineer with 2 years building LLM, RAG and multi-agent systems.",
    "skills": ["Python", "PyTorch", "LangChain", "FastAPI", "Docker"],
    "skill_groups": {"Core": ["Python", "PyTorch", "LangChain", "FastAPI", "Docker"]},
    "experience": [
        {
            "title": "AI Engineer",
            "company": "Example",
            "bullets": ["Built a clinical NLP pipeline and RAG assistant with LangChain."],
        }
    ],
    "projects": ["ColonAI | GitHub", "Medical imaging pipeline with PyTorch for colon cancer."],
}


def test_weights_total_100_and_eligibility_is_not_part_of_the_score():
    assert sum(WEIGHTS.values()) == 100
    assert "india_eligibility" not in WEIGHTS
    job = {
        "title": "Junior Machine Learning Engineer",
        "description": "Requirements: Python, PyTorch, LangChain and RAG. 1+ years of experience. Remote.",
        "remote_type": "remote",
        "is_startup": True,
    }
    eligible = calculate_score({**job, "eligibility_status": "ELIGIBLE_CONFIRMED"}, PROFILE)
    unknown = calculate_score({**job, "eligibility_status": "UNKNOWN_REQUIRES_REVIEW"}, PROFILE)
    assert eligible[0] == unknown[0]  # identical fit score
    assert unknown[2]["hard_eligible"] is False
    assert "cannot be prepared" in unknown[2]["explanation"]
    assert eligible[0] >= 85
    assert eligible[2]["band"] == "excellent"


def test_missing_requirements_and_breakdown_are_transparent():
    job = {
        "title": "ML Engineer",
        "description": "Requirements: Python, Rust, Spark and PyTorch. Nice to have: Kubernetes.",
        "remote_type": "remote",
    }
    score, breakdown, details = calculate_score(job, PROFILE)
    assert "Rust" in details["missing_required"]
    assert "Spark" in details["missing_required"]
    assert "Python" in details["matched_required"]
    assert set(breakdown["earned"]) == set(WEIGHTS)
    assert breakdown["maximum"] == 100
    assert 0 <= score <= 100
    assert details["explanation"]


def test_senior_staff_and_years_disqualifiers_cap_the_score():
    for title, text in (
        ("Senior Machine Learning Engineer", "Python, PyTorch, LangChain, RAG."),
        ("Staff AI Engineer", "Python, PyTorch, LangChain."),
        ("AI Engineer", "Python and PyTorch. 6+ years of experience required."),
    ):
        score, _breakdown, details = calculate_score(
            {"title": title, "description": text, "remote_type": "remote"}, PROFILE
        )
        assert details["disqualifiers"], title
        assert score <= DISQUALIFIER_CAP


def test_phd_clearance_and_language_requirements_are_disqualifiers():
    for text in (
        "PhD required. Python and PyTorch.",
        "Active security clearance needed. Python.",
        "Fluent German is required. Python and PyTorch.",
    ):
        _score, _breakdown, details = calculate_score(
            {"title": "Machine Learning Engineer", "description": text, "remote_type": "remote"}, PROFILE
        )
        assert details["disqualifiers"], text


def test_non_target_roles_score_low():
    score, _breakdown, details = calculate_score(
        {"title": "Account Executive", "description": "Sell our AI platform. Python a plus."}, PROFILE
    )
    assert score <= 30
    assert "Not an AI/ML target role." in details["disqualifiers"]


def test_bands():
    assert band_for(90) == "excellent"
    assert band_for(80) == "strong"
    assert band_for(72) == "review_carefully"
    assert band_for(50) == "below_threshold"


def test_adjacent_role_missing_core_language_is_disqualified():
    score, _breakdown, details = calculate_score(
        {
            "title": "Intermediate Backend Engineer",
            "description": "Requirements: Ruby on Rails, Go and PostgreSQL. You will integrate LLM features, "
            "AI agents and RAG pipelines into our platform.",
            "remote_type": "remote",
        },
        PROFILE,
    )
    assert details["role_relevance"]["tier"] == "adjacent"
    assert any("Ruby" in item for item in details["disqualifiers"])
    assert score <= DISQUALIFIER_CAP
