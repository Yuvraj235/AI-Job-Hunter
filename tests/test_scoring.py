from job_hunter.scoring import WEIGHTS, calculate_score


def test_score_uses_exact_weighted_rubric_and_stays_bounded():
    job = {
        "title": "AI Engineer",
        "description": "Python, PyTorch and RAG. Remote worldwide. 2 years experience.",
        "remote_type": "remote",
        "eligibility_status": "CONFIRMED_REMOTE_INDIA",
        "is_startup": True,
    }
    profile = {"skills": ["Python", "PyTorch", "RAG"]}
    score, breakdown, details = calculate_score(job, profile)
    assert sum(WEIGHTS.values()) == 100
    assert breakdown["maximum"] == 100
    assert score == 100
    assert details["matched_skills"] == ["Python", "PyTorch", "RAG"]


def test_unknown_eligibility_gets_no_country_points():
    score, breakdown, details = calculate_score(
        {"title": "AI Engineer", "description": "Python engineer", "remote_type": "unknown"},
        {"skills": ["Python"]},
    )
    assert breakdown["earned"]["india_eligibility"] == 0
    assert details["hard_eligible"] is False
    assert 0 <= score <= 100
