"""Lever and Ashby application-form adapters; tests use local data only."""

from __future__ import annotations

from job_hunter.ats_adapters import ADAPTERS, ASHBY, GREENHOUSE, LEVER, adapter_for, build_ats_form
from job_hunter.ats_adapters.ashby import ASHBY_PUBLIC_POSTINGS_DOCS
from job_hunter.ats_adapters.lever import LEVER_POSTINGS_API_DOCS
from job_hunter.browser import InspectedField

LEVER_URL = "https://jobs.lever.co/exampleai/6f1bb8de-5dc1-4a89-95a6-b32c5f517c35"
LEVER_EU_URL = "https://jobs.eu.lever.co/exampleai/6f1bb8de-5dc1-4a89-95a6-b32c5f517c35"
ASHBY_URL = "https://jobs.ashbyhq.com/exampleai/6f1bb8de-5dc1-4a89-95a6-b32c5f517c35/application"
GREENHOUSE_URL = "https://boards.greenhouse.io/exampleai/jobs/4012345"
PROFILE = {
    "full_name": "Test Candidate",
    "email": "candidate@example.test",
    "phone": "+91 99999 00000",
    "location": "Noida, India",
    "field_provenance": {
        "full_name": "cv", "email": "cv", "phone": "cv", "location": "cv",
        "links": {"linkedin": "cv", "github": "cv", "website": "cv"},
    },
    "links": {
        "linkedin": "https://linkedin.example/test",
        "github": "https://github.example/test",
        "website": "https://candidate.example.test",
    },
    "candidate_policy": {"physical_base_country": "India", "relocation_enabled": False},
}
NORMALIZED_QUESTIONS = [
    {"name": "first_name", "label": "First Name", "type": "text", "required": True},
    {"name": "last_name", "label": "Last Name", "type": "text", "required": True},
    {"name": "email", "label": "Email", "type": "text", "required": True},
    {"name": "phone", "label": "Phone", "type": "text", "required": False},
    {"name": "resume", "label": "Resume", "type": "file", "required": True},
    {"name": "cover_letter_text", "label": "Cover Letter", "type": "textarea", "required": False},
    {"name": "linkedin", "label": "LinkedIn profile", "type": "text", "required": True},
    {"name": "github", "label": "GitHub profile", "type": "text", "required": True},
    {"name": "website", "label": "Personal website", "type": "text", "required": True},
    {"name": "country", "label": "Which country do you currently live in?", "type": "select",
     "required": True, "options": ["India", "United States"]},
    {"name": "relocate", "label": "Are you willing to relocate?", "type": "select", "required": True,
     "options": ["Yes", "No"]},
    {"name": "city", "label": "City", "type": "text", "required": True},
    {"name": "location", "label": "Current location", "type": "text", "required": True},
    {"name": "notice", "label": "What is your notice period?", "type": "text", "required": True},
    {"name": "salary", "label": "What are your salary expectations?", "type": "text", "required": True},
    {"name": "visa", "label": "Will you require visa sponsorship?", "type": "text", "required": True},
    {"name": "authorization", "label": "Are you authorized to work?", "type": "text", "required": True},
    {"name": "start", "label": "When can you start?", "type": "text", "required": True},
    {"name": "experience", "label": "Years of professional experience", "type": "text", "required": True},
    {"name": "referral", "label": "How did you hear about us?", "type": "text", "required": True},
    {"name": "consent", "label": "I consent to the privacy policy", "type": "select", "required": True,
     "options": ["Yes"]},
    {"name": "gender", "label": "Gender", "type": "select", "required": True,
     "options": ["Female", "Male", "Decline"], "group": "compliance"},
]


def _fields(url: str) -> dict[str, dict]:
    return {
        item["field"]: item
        for item in build_ats_form(url, NORMALIZED_QUESTIONS, PROFILE, fetch_status="fetched",
                                   cover_letter="A truthful packet cover letter.", has_approved_cv=True)["questions"]
    }


def test_all_adapters_are_registered_and_detection_is_unambiguous():
    assert set(ADAPTERS) == {"greenhouse", "lever", "ashby"}
    assert adapter_for(LEVER_URL) is LEVER
    assert adapter_for(LEVER_EU_URL) is LEVER
    assert adapter_for(ASHBY_URL) is ASHBY
    assert adapter_for(GREENHOUSE_URL) is GREENHOUSE
    assert adapter_for("https://jobs.lever.co/exampleai") is None
    assert adapter_for("https://jobs.ashbyhq.com/exampleai") is None
    assert adapter_for("https://jobs.lever.co.evil.test/exampleai/6f1bb8de-5dc1-4a89-95a6-b32c5f517c35") is None
    assert adapter_for("https://example.test/careers/6f1bb8de-5dc1-4a89-95a6-b32c5f517c35") is None


def test_posting_references_capture_provider_board_id_and_lever_region():
    posting_id = "6f1bb8de-5dc1-4a89-95a6-b32c5f517c35"
    assert LEVER.posting_reference(LEVER_URL) == {
        "board": "exampleai", "posting_id": posting_id, "region": "global",
    }
    assert LEVER.posting_reference(LEVER_EU_URL) == {
        "board": "exampleai", "posting_id": posting_id, "region": "eu",
    }
    assert ASHBY.posting_reference(ASHBY_URL) == {"board": "exampleai", "posting_id": posting_id}
    assert LEVER.posting_reference("https://jobs.lever.co/exampleai/not-a-posting-id") is None
    assert ASHBY.posting_reference("https://jobs.ashbyhq.com/exampleai") is None


async def test_question_fetch_is_unavailable_with_documentation_and_never_calls_http(monkeypatch):
    async def forbidden_http(*args, **kwargs):
        raise AssertionError("Lever/Ashby form questions must not use undocumented or private endpoints")

    monkeypatch.setattr("job_hunter.sources.ats._status_of", forbidden_http)
    lever = await LEVER.fetch_questions(LEVER_URL)
    ashby = await ASHBY.fetch_questions(ASHBY_URL)
    assert lever.status == ashby.status == "unavailable"
    assert lever.posting == LEVER.posting_reference(LEVER_URL)
    assert ashby.posting == ASHBY.posting_reference(ASHBY_URL)
    assert LEVER_POSTINGS_API_DOCS in lever.detail and "does not expose custom application questions" in lever.detail
    assert ASHBY_PUBLIC_POSTINGS_DOCS in ashby.detail and "does not document application-question fields" in ashby.detail
    assert (await LEVER.fetch_questions("https://jobs.lever.co/exampleai")).status == "unsupported"
    assert (await ASHBY.fetch_questions("https://jobs.ashbyhq.com/exampleai")).status == "unsupported"


def test_offline_questions_map_all_shared_concepts_with_truth_and_owner_only_rules():
    expected_concepts = {
        "first_name": "first_name", "last_name": "last_name", "email": "email", "phone": "phone",
        "resume": "resume_file", "cover_letter_text": "cover_letter_text",
        "linkedin": "linkedin", "github": "github", "website": "website", "country": "current_country",
        "relocate": "willing_to_relocate", "city": "city", "location": "location", "notice": "notice_period",
        "salary": "salary_expectation", "visa": "visa_sponsorship", "authorization": "work_authorization",
        "start": "start_date", "experience": "years_of_experience", "referral": "how_did_you_hear",
        "consent": "consent", "gender": "demographic",
    }
    for url in (LEVER_URL, ASHBY_URL):
        fields = _fields(url)
        for name, value in {
            "first_name": "Test", "last_name": "Candidate", "email": "candidate@example.test",
            "phone": "+91 99999 00000", "resume": "approved tailored CV",
            "cover_letter_text": "A truthful packet cover letter.",
            "linkedin": "https://linkedin.example/test", "github": "https://github.example/test",
            "website": "https://candidate.example.test", "country": "India", "relocate": "No",
            "city": "Noida", "location": "Noida, India",
        }.items():
            assert fields[name]["value"] == value
        assert fields["country"]["source"] == fields["relocate"]["source"] == "candidate_policy"
        assert fields["linkedin"]["source"] == fields["github"]["source"] == "cv"
        assert fields["notice"]["status"] == fields["salary"]["status"] == "missing"
        assert fields["visa"]["status"] == fields["authorization"]["status"] == "missing"
        assert fields["start"]["status"] == fields["experience"]["status"] == "missing"
        assert fields["referral"]["status"] == "missing"
        assert fields["consent"]["status"] == fields["gender"]["status"] == "owner_only"
        assert fields["consent"]["value"] == fields["gender"]["value"] == ""
        assert {name: fields[name]["concept"] for name in expected_concepts} == expected_concepts


def test_options_must_match_and_owner_only_questions_ignore_dashboard_answers():
    questions = [
        {"name": "country", "label": "Country", "type": "select", "required": True,
         "options": ["United States", "Canada"]},
        {"name": "consent", "label": "I agree to the privacy terms", "type": "select", "required": True,
         "options": ["Yes"]},
        {"name": "gender", "label": "Gender", "type": "select", "required": True,
         "options": ["Female", "Male"]},
    ]
    for url in (LEVER_URL, ASHBY_URL):
        form = build_ats_form(url, questions, PROFILE, fetch_status="fetched",
                              owner_answers={"consent": "Yes", "gender": "Female"})
        fields = {item["field"]: item for item in form["questions"]}
        assert fields["country"]["status"] == "ambiguous"
        assert fields["consent"]["status"] == fields["gender"]["status"] == "owner_only"


def test_offline_browser_inspection_fields_can_be_mapped_directly():
    questions = [
        InspectedField("country", "Country of residence", "select", True, "#country", ["India", "US"]),
        InspectedField("notice", "Notice period", "text", True, "#notice"),
    ]
    for adapter in (LEVER, ASHBY):
        proposals = adapter.propose_answers(questions, PROFILE, owner_answers={}, cover_letter="",
                                            has_approved_cv=False)
        fields = {item.field: item for item in proposals}
        assert (fields["country"].value, fields["country"].source, fields["country"].status) == (
            "India", "candidate_policy", "answered")
        assert fields["notice"].status == "missing"


def test_shared_mapper_keeps_greenhouse_answers_identical():
    greenhouse = build_ats_form(GREENHOUSE_URL, NORMALIZED_QUESTIONS, PROFILE, fetch_status="fetched",
                                cover_letter="A truthful packet cover letter.", has_approved_cv=True)
    lever = build_ats_form(LEVER_URL, NORMALIZED_QUESTIONS, PROFILE, fetch_status="fetched",
                           cover_letter="A truthful packet cover letter.", has_approved_cv=True)
    ashby = build_ats_form(ASHBY_URL, NORMALIZED_QUESTIONS, PROFILE, fetch_status="fetched",
                           cover_letter="A truthful packet cover letter.", has_approved_cv=True)
    assert greenhouse["questions"] == lever["questions"] == ashby["questions"]
