"""Phase B: Greenhouse question mapping and canonical posting identity (local data, no network).

Every Greenhouse posting has its own question set, so these tests feed several different
forms and check that each question is mapped by its own field name and label, that answers carry
their provenance, and that anything unverified, ambiguous or personal is left for the owner.
"""

from __future__ import annotations

import copy

import pytest

from job_hunter.ats_adapters import (
    GREENHOUSE,
    adapter_for,
    build_ats_form,
    concept_for,
    questions_from_form,
    refresh_ats_form,
)
from job_hunter.postings import canonical_posting_key

URL = "https://boards.greenhouse.io/exampleai/jobs/4012345"
PROFILE = {
    "full_name": "Test Candidate",
    "email": "candidate@example.test",
    "phone": "+91 99999 00000",
    "field_provenance": {"full_name": "cv", "email": "cv", "phone": "cv"},
    "candidate_policy": {"physical_base_country": "India", "relocation_enabled": False},
}
FORM_A = [
    {"name": "first_name", "label": "First Name", "type": "input_text", "required": True},
    {"name": "last_name", "label": "Last Name", "type": "input_text", "required": True},
    {"name": "email", "label": "Email", "type": "input_text", "required": True},
    {"name": "phone", "label": "Phone", "type": "input_text", "required": False},
    {"name": "resume", "label": "Resume/CV", "type": "input_file", "required": True},
    {"name": "question_111", "label": "What is your notice period?", "type": "input_text", "required": True},
    {"name": "question_222", "label": "Will you now or in the future require visa sponsorship?",
     "type": "multi_value_single_select", "required": True, "options": ["Yes", "No"]},
    {"name": "gender", "label": "Gender", "type": "multi_value_single_select", "required": False,
     "options": ["Male", "Female", "Decline to self identify"], "group": "compliance"},
]
#: A different employer's form: other questions, other names, its own options.
FORM_B = [
    {"name": "first_name", "label": "First Name", "type": "input_text", "required": True},
    {"name": "question_9", "label": "LinkedIn Profile", "type": "input_text", "required": True},
    {"name": "question_10", "label": "Which country do you currently live in?", "type": "multi_value_single_select",
     "required": True, "options": ["India", "United States", "Other"]},
    {"name": "question_11", "label": "Are you willing to relocate?", "type": "multi_value_single_select",
     "required": True, "options": ["Yes", "No"]},
    {"name": "question_12", "label": "Describe a project you are proud of", "type": "textarea", "required": True},
    {"name": "question_13", "label": "I consent to the processing of my personal data", "type": "multi_value_multi_select",
     "required": True, "options": ["Yes"]},
    {"name": "question_14", "label": "Race", "type": "multi_value_single_select", "required": True,
     "options": ["Asian", "Decline"], "group": "compliance"},
    {"name": "question_9", "label": "LinkedIn Profile (duplicate entry)", "type": "input_text", "required": True},
    {"name": "token", "label": "", "type": "input_hidden", "required": False},
    {"name": "cover_letter_text", "label": "Cover Letter", "type": "textarea", "required": False},
]


def _fields(form: dict) -> dict[str, dict]:
    return {item["field"]: item for item in form["questions"]}


# --------------------------------------------------------------------------- detection
def test_detects_greenhouse_postings_by_url_shape_not_by_assumption():
    assert adapter_for(URL) is GREENHOUSE
    assert adapter_for("https://job-boards.greenhouse.io/exampleai/jobs/4012345") is GREENHOUSE
    assert GREENHOUSE.posting_reference(URL) == {"board": "exampleai", "posting_id": "4012345"}
    assert adapter_for("https://boards.greenhouse.io/exampleai") is None  # a board, not a posting
    assert adapter_for("https://jobs.lever.co/exampleai/abc-123") is None
    assert adapter_for("https://example.ai/careers/ml-engineer") is None
    assert build_ats_form("https://example.ai/careers/x", FORM_A, PROFILE, fetch_status="fetched") == {}


@pytest.mark.parametrize(("label", "concept"), [
    ("What is your notice period?", "notice_period"),
    ("Will you require visa sponsorship?", "visa_sponsorship"),
    ("Are you legally authorized to work in India?", "work_authorization"),
    ("What are your salary expectations?", "salary_expectation"),
    ("How many years of experience do you have with Python?", "years_of_experience"),
    ("I agree to the privacy policy", "consent"),
    ("Pronouns", "demographic"),
    ("How did you hear about us?", "how_did_you_hear"),
    ("Tell us about your favourite paper", ""),
])
def test_question_labels_map_to_concepts(label, concept):
    assert concept_for(label) == concept


# --------------------------------------------------------------------------- mapping
def test_verified_facts_are_proposed_with_provenance_and_the_rest_blocks():
    form = build_ats_form(URL, FORM_A, PROFILE, fetch_status="fetched", has_approved_cv=True)
    fields = _fields(form)
    assert (fields["first_name"]["value"], fields["first_name"]["source"]) == ("Test", "cv")
    assert (fields["last_name"]["value"], fields["last_name"]["status"]) == ("Candidate", "answered")
    assert (fields["email"]["value"], fields["email"]["source"]) == ("candidate@example.test", "cv")
    assert fields["resume"]["source"] == "approved_cv" and fields["resume"]["status"] == "answered"
    # Notice period and sponsorship are never invented: they need the owner.
    assert fields["question_111"]["status"] == "missing" and fields["question_111"]["blocking"]
    assert fields["question_222"]["status"] == "missing" and fields["question_222"]["value"] == ""
    # Optional self-identification is left blank, never answered.
    assert fields["gender"]["status"] == "skipped" and fields["gender"]["value"] == ""
    assert {item["field"] for item in form["blocking"]} == {"question_111", "question_222"}
    assert form["complete"] is False and form["posting"] == {"board": "exampleai", "posting_id": "4012345"}


def test_a_packet_without_an_approved_cv_blocks_on_the_resume_field():
    fields = _fields(build_ats_form(URL, FORM_A, PROFILE, fetch_status="fetched", has_approved_cv=False))
    assert fields["resume"]["status"] == "missing" and fields["resume"]["blocking"]


def test_owner_answers_complete_the_form_but_must_be_an_offered_option():
    answers = {"question_111": "30 days", "question_222": "no"}
    form = build_ats_form(URL, FORM_A, PROFILE, fetch_status="fetched", owner_answers=answers, has_approved_cv=True)
    fields = _fields(form)
    assert (fields["question_111"]["value"], fields["question_111"]["source"]) == ("30 days", "owner_answer")
    assert fields["question_222"]["value"] == "No"  # normalised to the employer's own option
    assert form["blocking"] == [] and form["complete"] is True

    unclear = build_ats_form(URL, FORM_A, PROFILE, fetch_status="fetched", has_approved_cv=True,
                             owner_answers={"question_111": "30 days", "question_222": "Maybe later"})
    assert _fields(unclear)["question_222"]["status"] == "ambiguous"
    assert [item["field"] for item in unclear["blocking"]] == ["question_222"]


def test_a_form_that_could_not_be_fetched_is_never_complete():
    form = build_ats_form(URL, [], PROFILE, fetch_status="unavailable")
    assert form["questions"] == [] and form["blocking"] == [] and form["complete"] is False


def test_saved_answers_are_reused_by_concept_or_exact_label():
    profile = copy.deepcopy(PROFILE)
    profile["candidate_confirmed"] = {"answers": {
        "notice_period": "Immediately available",
        "question:describe a project you are proud of": "A RAG evaluation harness.",
    }}
    fields = _fields(build_ats_form(URL, FORM_A + FORM_B[4:5], profile, fetch_status="fetched", has_approved_cv=True))
    assert (fields["question_111"]["value"], fields["question_111"]["source"]) == (
        "Immediately available", "owner_saved_answer")
    assert fields["question_12"]["source"] == "owner_saved_answer"


def test_each_form_is_mapped_from_its_own_questions():
    form = build_ats_form(URL, FORM_B, PROFILE, fetch_status="fetched", cover_letter="Dear team, ...")
    fields = _fields(form)
    assert len([item for item in form["questions"] if item["field"] == "question_9"]) == 1  # de-duplicated
    assert "token" not in fields  # hidden inputs are never part of the plan
    # A LinkedIn link that is not in the CV or confirmed by the candidate is never filled.
    assert fields["question_9"]["status"] == "missing" and fields["question_9"]["blocking"]
    # Country and relocation come from the candidate's stated policy, as an offered option.
    assert (fields["question_10"]["value"], fields["question_10"]["source"]) == ("India", "candidate_policy")
    assert (fields["question_11"]["value"], fields["question_11"]["source"]) == ("No", "candidate_policy")
    # An employer question with no verified answer waits for the owner.
    assert fields["question_12"]["status"] == "missing"
    assert fields["cover_letter_text"]["source"] == "packet_cover_letter"
    assert {item["field"] for item in form["blocking"]} == {"question_9", "question_12"}


def test_consent_and_demographic_questions_are_never_answered_even_with_an_owner_value():
    form = build_ats_form(URL, FORM_B, PROFILE, fetch_status="fetched",
                          owner_answers={"question_13": "Yes", "question_14": "Asian"})
    fields = _fields(form)
    for name in ("question_13", "question_14"):
        assert fields[name]["status"] == "owner_only" and fields[name]["value"] == ""
        assert fields[name]["blocking"] is False  # the owner answers it on the form after the hand-off
    assert {item["field"] for item in form["owner_on_form"]} == {"question_13", "question_14"}


def test_a_name_with_more_than_two_words_needs_the_owner_to_split_it():
    profile = {**PROFILE, "full_name": "Test Middle Candidate"}
    fields = _fields(build_ats_form(URL, FORM_A, profile, fetch_status="fetched", has_approved_cv=True))
    assert fields["first_name"]["status"] == "ambiguous" and fields["first_name"]["blocking"]
    answered = _fields(build_ats_form(URL, FORM_A, profile, fetch_status="fetched", has_approved_cv=True,
                                      owner_answers={"first_name": "Test", "last_name": "Middle Candidate"}))
    assert answered["last_name"]["value"] == "Middle Candidate" and answered["last_name"]["source"] == "owner_answer"


def test_refresh_re_maps_the_stored_questions_without_fetching():
    form = build_ats_form(URL, FORM_A, PROFILE, fetch_status="fetched", fetched_at="2026-12-07T08:00:00+00:00",
                          has_approved_cv=True)
    assert [q["name"] for q in questions_from_form(form)] == [q["name"] for q in FORM_A]
    refreshed = refresh_ats_form(form, PROFILE, url=URL, owner_answers={"question_111": "30 days",
                                                                        "question_222": "Yes"},
                                 cover_letter="", has_approved_cv=True)
    assert refreshed["fetched_at"] == "2026-12-07T08:00:00+00:00" and refreshed["fetch_status"] == "fetched"
    assert refreshed["complete"] is True and _fields(refreshed)["question_222"]["value"] == "Yes"


# --------------------------------------------------------------------------- canonical posting
@pytest.mark.parametrize("url", [
    "https://boards.greenhouse.io/exampleai/jobs/4012345",
    "https://job-boards.greenhouse.io/exampleai/jobs/4012345?utm_source=jobicy",
    "https://boards.greenhouse.io/embed/job_app?for=exampleai&token=4012345",
    "https://boards-api.greenhouse.io/v1/boards/exampleai/jobs/4012345",
])
def test_every_shape_of_the_same_greenhouse_posting_has_one_key(url):
    assert canonical_posting_key(url) == "ats:greenhouse:exampleai:4012345"


def test_other_employer_pages_keep_only_identifying_parameters():
    assert canonical_posting_key("https://www.example.ai/careers/ml-engineer/?utm=1#apply") == (
        "url:example.ai/careers/ml-engineer")
    assert canonical_posting_key("https://example.ai/careers?jobid=7&utm=x") == "url:example.ai/careers?jobid=7"
    assert canonical_posting_key("https://example.ai/careers?jobid=7") != canonical_posting_key(
        "https://example.ai/careers?jobid=8")


@pytest.mark.parametrize("url", ["", "ftp://example.ai/x", "https://u:p@example.ai/x", "https://example.ai:8443/x"])
def test_unusable_urls_have_no_posting_key(url):
    assert canonical_posting_key(url) == ""
