from job_hunter.resume_import import extract_profile


def test_extract_profile_keeps_only_location_from_link_header():
    text = (
        "Yuvraj Pratap Singh\n"
        "AI Engineer\n"
        "ps@example.com | yuvraj.dev | linkedin.com/in/yuvraj | github.com/Yuvraj | Noida, India\n"
        "PROFESSIONAL SUMMARY\n"
        "AI engineer with 2 years of experience."
    )
    profile = extract_profile(text, "resumes/test.pdf", "a" * 64)
    assert profile["location"] == "Noida, India"
