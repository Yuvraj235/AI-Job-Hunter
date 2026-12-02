"""Company-first lookup of aggregator listings on employer ATS boards (no network)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from job_hunter import orchestrator
from job_hunter.models import AtsBoard, Job
from job_hunter.sources import ats
from job_hunter.sources.api_sources import WorkableBoardSource, workable_location
from tests.test_orchestrator_pipeline import env  # noqa: F401  (fixture)

GH = "https://boards-api.greenhouse.io/v1/boards/{}/jobs"
SR = "https://api.smartrecruiters.com/v1/companies/{}/postings"
WK = "https://www.workable.com/api/accounts/{}"
PE = "https://{}.jobs.personio.de/xml"


def fake_boards(monkeypatch, responses: dict[str, Any]) -> list[str]:
    """Serve ``responses`` by URL; everything else is a 404 (board does not exist)."""
    calls: list[str] = []

    async def fake_status(client, url, *, params=None, text=False):
        calls.append(url)
        value = responses.get(url)
        if value is None:
            return 404, None
        if isinstance(value, tuple):
            return value
        return 200, value

    monkeypatch.setattr(ats, "_status_of", fake_status)
    return calls


def test_candidate_board_slugs_keep_descriptive_suffixes_as_a_variant():
    assert ats.candidate_board_slugs("John Snow Labs") == [
        "johnsnow", "john-snow", "johnsnowlabs", "john-snow-labs",
    ]
    assert ats.candidate_board_slugs("Tether Operations Limited")[:2] == ["tether", "tetheroperations"]
    assert ats.candidate_board_slugs("Acme AI, Inc.") == ["acmeai", "acme-ai"]
    assert ats.candidate_board_slugs("") == []


def test_same_employer_and_relaxed_titles():
    assert ats.same_employer("John Snow Labs", "John Snow Labs Inc.")
    assert ats.same_employer("Personio", "Personio SE & Co. KG")
    assert not ats.same_employer("Acme", "Globex Corporation")
    assert not ats.same_employer("AI", "OpenAI")
    assert ats._relaxed_title("AI/ML Engineer - Fully Remote | Upto $85/hr") == "ai ml engineer"
    assert ats._relaxed_title("ML Engineer - Remote $120k/yr") == "ml engineer"
    # Places are never dropped: an India posting does not match a US title.
    assert ats._relaxed_title("ML Engineer - India") != ats._relaxed_title("ML Engineer - US")


@pytest.mark.asyncio
async def test_smartrecruiters_match_uses_posting_details_and_employer_name(monkeypatch):
    listing = {
        "content": [
            {
                "id": "744000098688234",
                "name": "AI Agent Developer (Remote)",
                "company": {"identifier": "Winbold", "name": "Winbold"},
                "location": {"fullLocation": "Bengaluru, KA, India", "remote": True},
            }
        ]
    }
    detail = {
        "postingUrl": "https://jobs.smartrecruiters.com/Winbold/744000098688234-ai-agent-developer",
        "applyUrl": "https://jobs.smartrecruiters.com/Winbold/744000098688234-ai-agent-developer?oga=true",
        "location": {"fullLocation": "Bengaluru, Karnataka, India", "remote": True},
        "jobAd": {"sections": {"jobDescription": {"title": "Job Description", "text": "<p>Build LLM agents.</p>"}}},
    }
    fake_boards(monkeypatch, {SR.format("winbold"): listing, SR.format("winbold") + "/744000098688234": detail})
    found = await ats.find_official_posting("Winbold", "AI Agent Developer")
    assert found["provider"] == "smartrecruiters" and found["match"] == "exact"
    assert found["posting_url"] == detail["postingUrl"]
    assert found["application_url"] == detail["applyUrl"]
    assert found["location"] == "Bengaluru, Karnataka, India"
    assert found["workplace"] == "remote"
    assert "Build LLM agents." in found["content"] and "Job Description" not in found["content"]
    assert "board employer: Winbold" in found["evidence"]

    # Same title on a board that reports a different employer: rejected.
    listing["content"][0]["company"] = {"identifier": "winbold", "name": "Globex Corporation"}
    fake_boards(monkeypatch, {SR.format("winbold"): listing})
    assert await ats.find_official_posting("Winbold", "AI Agent Developer") is None


@pytest.mark.asyncio
async def test_workable_lookup_reads_region_state_and_checks_account_name(monkeypatch):
    account = {
        "name": "Pavago",
        "jobs": [
            {
                "title": "AI Engineer / AI Automation Specialist",
                "state": "Karnataka",  # region, not a publication state
                "city": "Bengaluru",
                "country": "India",
                "telecommuting": True,
                "shortcode": "704AC18A49",
                "url": "https://apply.workable.com/j/704AC18A49",
                "application_url": "https://apply.workable.com/j/704AC18A49/apply",
                "description": "<p>Automate workflows with LLMs.</p>",
                "locations": [{"city": "Bengaluru", "region": "Karnataka", "country": "India", "hidden": False}],
            },
            {"title": "AI Engineer / AI Automation Specialist", "state": "closed", "url": "https://x/closed"},
        ],
    }
    fake_boards(monkeypatch, {WK.format("pavago"): account})
    found = await ats.find_official_posting("Pavago", "AI Engineer / AI Automation Specialist")
    assert found["provider"] == "workable"
    assert found["posting_url"] == "https://apply.workable.com/j/704AC18A49"
    assert found["application_url"].endswith("/apply")
    assert found["location"] == "Bengaluru, Karnataka, India"
    assert found["workplace"] == "remote"
    assert found["content"] == "Automate workflows with LLMs."

    account["name"] = "Some Other Company"
    assert await ats.find_official_posting("Pavago", "AI Engineer / AI Automation Specialist") is None


@pytest.mark.asyncio
async def test_personio_lookup_builds_posting_url_from_position_id(monkeypatch):
    feed = """<?xml version="1.0" encoding="UTF-8"?>
    <workzag-jobs><position><id>2908898</id><subcompany>Acme Robotics GmbH</subcompany>
    <office>Remote (India)</office><additionalOffices><office>Berlin</office></additionalOffices>
    <name>Machine Learning Engineer</name>
    <jobDescriptions><jobDescription><name>Your role</name><value>&lt;p&gt;Train models.&lt;/p&gt;</value>
    </jobDescription></jobDescriptions></position></workzag-jobs>"""
    fake_boards(monkeypatch, {PE.format("acmerobotics"): feed})
    found = await ats.find_official_posting("Acme Robotics", "Machine Learning Engineer")
    assert found["provider"] == "personio"
    assert found["posting_url"] == "https://acmerobotics.jobs.personio.de/job/2908898?language=en"
    assert found["location"] == "Remote (India); Berlin"
    assert found["workplace"] == "remote"
    assert "Train models." in found["content"]


@pytest.mark.asyncio
async def test_relaxed_match_only_when_unambiguous(monkeypatch):
    board = {"jobs": [{"title": "AI/ML Engineer", "absolute_url": "https://boards.greenhouse.io/acme/jobs/1"}]}
    fake_boards(monkeypatch, {GH.format("acme"): board})
    found = await ats.find_official_posting("Acme", "AI/ML Engineer - Fully Remote | Upto $85/hr")
    assert found["match"] == "relaxed"

    board["jobs"].append({"title": "AI/ML Engineer - Remote", "absolute_url": "https://boards.greenhouse.io/acme/jobs/2"})
    assert await ats.find_official_posting("Acme", "AI/ML Engineer - Fully Remote | Upto $85/hr") is None

    board["jobs"] = [{"title": "ML Engineer - US", "absolute_url": "https://boards.greenhouse.io/acme/jobs/3"}]
    assert await ats.find_official_posting("Acme", "ML Engineer - India") is None


@pytest.mark.asyncio
async def test_same_title_in_several_places_prefers_the_single_india_posting(monkeypatch):
    rows = [
        {"title": "Data Scientist", "absolute_url": "https://boards.greenhouse.io/acme/jobs/1", "location": {"name": "Austin, US"}},
        {"title": "Data Scientist", "absolute_url": "https://boards.greenhouse.io/acme/jobs/2", "location": {"name": "Remote, India"}},
    ]
    fake_boards(monkeypatch, {GH.format("acme"): {"jobs": rows}})
    found = await ats.find_official_posting("Acme", "Data Scientist")
    assert found["posting_url"].endswith("/2") and found["match"] == "exact"

    rows[1]["location"] = {"name": "Paris, France"}
    found = await ats.find_official_posting("Acme", "Data Scientist")
    assert found["posting_url"].endswith("/1") and found["match"] == "exact_first_of_2"


@pytest.mark.asyncio
async def test_known_boards_are_checked_first_and_cached(monkeypatch):
    board = {"name": "Acme", "jobs": [{"title": "LLM Engineer", "shortcode": "ABCDE12345",
                                       "url": "https://apply.workable.com/j/ABCDE12345",
                                       "description": "<p>Build LLM agents.</p>"}]}
    calls = fake_boards(monkeypatch, {WK.format("acme-careers"): board})
    cache: dict = {}
    found = await ats.find_official_posting(
        "Acme", "LLM Engineer", known_boards=[("workable", "acme-careers")], cache=cache
    )
    assert found["slug"] == "acme-careers" and found["board_source"] == "known"
    assert found["content"] == "Build LLM agents."
    # One list call, one description call; no name guessing needed.
    assert calls == [WK.format("acme-careers")] * 2
    await ats.find_official_posting("Acme", "LLM Engineer", known_boards=[("workable", "acme-careers")], cache=cache)
    assert calls == [WK.format("acme-careers")] * 2  # served from the scan cache

    # A match whose description cannot be fetched is reported as retryable, not as found.
    async def list_only(client, url, *, params=None, text=False):
        return (200, board) if not params else (503, None)

    monkeypatch.setattr(ats, "_status_of", list_only)
    report: dict = {}
    assert await ats.find_official_posting(
        "Acme", "LLM Engineer", known_boards=[("workable", "acme-careers")], report=report
    ) is None
    assert report["transient_failures"] == 1
    # Unsupported providers and malformed slugs in the known list are ignored.
    assert await ats.find_official_posting(
        "Nobody", "LLM Engineer", known_boards=[("recruitee", "x"), ("workable", "bad/slug")]
    ) is None


@pytest.mark.asyncio
async def test_unreachable_boards_are_reported_as_transient(monkeypatch):
    async def failing(client, url, *, params=None, text=False):
        return 503, None

    monkeypatch.setattr(ats, "_status_of", failing)
    report: dict = {}
    assert await ats.find_official_posting("Acme", "LLM Engineer", report=report) is None
    assert report["transient_failures"] == report["boards_checked"] == len(ats.LOOKUP_PROVIDERS)

    fake_boards(monkeypatch, {})
    report = {}
    assert await ats.find_official_posting("Acme", "LLM Engineer", report=report) is None
    assert report.get("transient_failures", 0) == 0


@pytest.mark.asyncio
async def test_workable_adapter_reads_widget_api_shape():
    row = {
        "title": "Open-Source ML Engineer",
        "state": "Île-de-France",
        "city": "Paris",
        "country": "France",
        "telecommuting": True,
        "url": "https://apply.workable.com/j/81B46579FE",
        "application_url": "https://apply.workable.com/j/81B46579FE/apply",
        "shortcode": "81B46579FE",
        "locations": [{"city": "Paris", "region": "Île-de-France", "country": "France", "hidden": False}],
    }
    assert workable_location(row) == "Paris, Île-de-France, France"
    source = WorkableBoardSource("huggingface", "Hugging Face")
    source._get_json = AsyncMock(return_value={"name": "Hugging Face", "jobs": [row]})
    result = await source.fetch(10)
    assert result.error == "" and len(result.jobs) == 1
    assert result.jobs[0].location == "Paris, Île-de-France, France"
    assert result.jobs[0].country == "France"
    assert result.jobs[0].remote_type == "remote"


@pytest.mark.asyncio
async def test_orchestrator_skips_recent_misses_and_retries_after_transient_failures(env, monkeypatch):  # noqa: F811
    session = env
    job = Job(fingerprint="f1", source="himalayas", source_job_id="1", title="LLM Engineer",
              company="Acme", description="", source_url="https://himalayas.app/x")
    session.add(job)
    session.add(AtsBoard(provider="workable", slug="acme-careers", company="Acme", company_key="acme"))
    session.commit()

    seen: list[dict] = []

    async def miss(company, title, *, known_boards=None, cache=None, report=None):
        seen.append({"known": known_boards})
        report.update({"boards_checked": 3})
        return None

    monkeypatch.setattr(orchestrator, "find_official_posting", miss)
    orch = orchestrator.PersistentOrchestrator(session)
    assert await orch._find_official_posting(job) is False
    assert seen[0]["known"] == [("workable", "acme-careers")]
    meta = job.metadata_json["official_posting_lookup_meta"]
    assert job.metadata_json["official_posting_lookup"] == "not_found"
    assert meta["version"] == ats.OFFICIAL_LOOKUP_VERSION and meta["boards_checked"] == 3

    # A recent miss is not looked up again (no budget used) unless forced by a recheck.
    budget = orch.official_lookups_remaining
    assert await orch._find_official_posting(job) is False
    assert len(seen) == 1 and orch.official_lookups_remaining == budget
    assert await orch._find_official_posting(job, force=True) is False
    assert len(seen) == 2

    # An old miss is retried.
    old = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    job.metadata_json = {**job.metadata_json, "official_posting_lookup_meta": {**meta, "checked_at": old}}
    assert await orch._find_official_posting(job) is False
    assert len(seen) == 3

    # Unreachable boards are not recorded as a miss, so the next scan tries again.
    job2 = Job(fingerprint="f2", source="himalayas", source_job_id="2", title="Data Scientist",
               company="Beta", description="", source_url="https://himalayas.app/y")
    session.add(job2)
    session.commit()

    async def unreachable(company, title, *, known_boards=None, cache=None, report=None):
        report.update({"boards_checked": 6, "transient_failures": 6})
        return None

    monkeypatch.setattr(orchestrator, "find_official_posting", unreachable)
    assert await orch._find_official_posting(job2) is False
    assert "official_posting_lookup" not in (job2.metadata_json or {})


def test_hooks_skip_hiring_process_sentences_and_trim_glued_headings():
    from job_hunter.writing import _strip_leading_heading, pick_company_hook
    from tests.test_tailoring_and_writing import PROFILE

    assert _strip_leading_heading(
        "Business Hours About the Role At Pavago, one of our clients builds AI agents."
    ) == "At Pavago, one of our clients builds AI agents."
    assert _strip_leading_heading("Company Description: Acme builds clinical LLM pipelines.") == (
        "Acme builds clinical LLM pipelines."
    )
    # A sentence that merely starts with capitalised words is left alone.
    unchanged = "The Machine Learning Team At Acme builds our AI platform."
    assert _strip_leading_heading(unchanged) == unchanged

    job = {
        "title": "AI Engineer",
        "official_vacancy_url": "https://jobs.example.com/acme/1",
        "description": (
            "Technical Interview Candidates who pass the assessment will meet our AI Engineering team. "
            "Our team builds AI agents that automate clinical workflows for hospitals."
        ),
    }
    hook = pick_company_hook({"evidence": []}, job, PROFILE)
    assert hook["quote"] == "Our team builds AI agents that automate clinical workflows for hospitals."
    assert hook["url"] == "https://jobs.example.com/acme/1"


def test_api_endpoints_are_not_kept_as_the_official_posting_page():
    assert orchestrator._is_api_url("https://api.smartrecruiters.com/v1/companies/x/postings/1")
    assert orchestrator._is_api_url("https://boards-api.greenhouse.io/v1/boards/x/jobs/1")
    assert orchestrator._is_api_url("https://www.workable.com/api/accounts/x")
    assert orchestrator._is_api_url("https://x.jobs.personio.de/xml")
    assert not orchestrator._is_api_url("https://jobs.smartrecruiters.com/X/1-ml-engineer")
    assert not orchestrator._is_api_url("https://apply.workable.com/j/ABC123")


@pytest.mark.asyncio
async def test_vacancy_check_keeps_the_human_posting_url(env, monkeypatch):  # noqa: F811
    session = env

    async def api_checked(provider, slug, url="", posting_id=""):
        return {"status": "open", "checked_url": f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/1",
                "evidence": "listed", "checked_at": "now"}

    monkeypatch.setattr(orchestrator, "verify_vacancy", api_checked)
    page = "https://jobs.smartrecruiters.com/Winbold/744000098688234-ai-agent-developer"
    job = Job(fingerprint="f3", source="himalayas", source_job_id="3", title="AI Agent Developer",
              company="Winbold", description="", source_url="https://himalayas.app/z",
              application_url=page + "?oga=true", official_vacancy_url=page)
    session.add(job)
    session.commit()
    orch = orchestrator.PersistentOrchestrator(session)
    await orch._verify_official_vacancy(job)
    assert job.official_vacancy_url == page
    assert job.metadata_json["official_vacancy_check"]["checked_url"].startswith("https://api.")
    # A previously stored API endpoint is replaced by the page.
    job.official_vacancy_url = "https://api.smartrecruiters.com/v1/companies/winbold/postings/1"
    await orch._verify_official_vacancy(job)
    assert job.official_vacancy_url == page + "?oga=true"


@pytest.mark.asyncio
async def test_recheck_keeps_verified_link_unless_the_board_confirms_it_is_gone(env, monkeypatch):  # noqa: F811
    session = env
    url = "https://apply.workable.com/j/704AC18A49/apply"
    job = Job(fingerprint="f4", source="himalayas", source_job_id="4", title="AI Engineer",
              company="Pavago", description="", source_url="https://himalayas.app/p", application_url=url,
              metadata_json={"official_posting_lookup": {"provider": "workable", "slug": "pavago"}})
    session.add(job)
    session.commit()
    orch = orchestrator.PersistentOrchestrator(session)
    monkeypatch.setattr(orch, "process_job", AsyncMock())

    async def unreachable(company, title, *, known_boards=None, cache=None, report=None):
        report.update({"boards_checked": 1, "transient_failures": 1})
        return None

    monkeypatch.setattr(orchestrator, "find_official_posting", unreachable)
    await orch.recheck_job(job)
    assert job.application_url == url  # board unreadable: verified link kept

    async def gone(company, title, *, known_boards=None, cache=None, report=None):
        report.update({"boards_checked": 6})
        return None

    monkeypatch.setattr(orchestrator, "find_official_posting", gone)
    await orch.recheck_job(job)
    assert job.application_url == ""  # confirmed absent from the employer's board
    assert job.metadata_json["official_posting_lookup"] == "not_found"


@pytest.mark.asyncio
async def test_large_boards_are_kept_for_lookups_but_not_scanned(env, monkeypatch):  # noqa: F811
    session = env
    job = Job(fingerprint="f5", source="himalayas", source_job_id="5", title="AI Engineer",
              company="Pavago", description="", source_url="https://himalayas.app/q")
    session.add(job)
    session.commit()

    async def found(company, title, *, known_boards=None, cache=None, report=None):
        return {"provider": "workable", "slug": "pavago", "posting_url": "https://apply.workable.com/j/X1",
                "application_url": "https://apply.workable.com/j/X1/apply", "title": title,
                "location": "India", "content": "Build agents.", "workplace": "remote",
                "match": "exact", "board_source": "company_name", "board_size": 2616, "evidence": "e"}

    monkeypatch.setattr(orchestrator, "find_official_posting", found)
    orch = orchestrator.PersistentOrchestrator(session)
    assert await orch._find_official_posting(job) is True
    board = session.query(AtsBoard).filter_by(provider="workable", slug="pavago").one()
    assert board.status == "lookup_only" and board.last_job_count == 2616
    assert "workable" not in orch.discovered_boards()  # not scanned daily
    assert orch._known_boards(job) == [("workable", "pavago")]  # still checked first in lookups
