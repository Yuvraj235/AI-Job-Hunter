import httpx
import pytest

from job_hunter.sources import ats
from job_hunter.sources.ats import (
    detect_ats,
    detect_ats_details,
    extract_posting_id,
    fetch_greenhouse_questions,
    verify_vacancy,
)

LEVER_ID = "0b3f8a5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
ASHBY_ID = "9a8b7c6d-1234-4abc-9def-0123456789ab"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://boards.greenhouse.io/exampleai/jobs/4012345", ("greenhouse", "exampleai")),
        ("https://job-boards.greenhouse.io/exampleai/jobs/4012345", ("greenhouse", "exampleai")),
        ("https://job-boards.eu.greenhouse.io/exampleai", ("greenhouse", "exampleai")),
        (
            "https://boards.greenhouse.io/embed/job_app?for=exampleai&token=4012345",
            ("greenhouse", "exampleai"),
        ),
        ("https://boards-api.greenhouse.io/v1/boards/exampleai/jobs", ("greenhouse", "exampleai")),
        (f"https://jobs.lever.co/example-ai/{LEVER_ID}/apply", ("lever", "example-ai")),
        (f"https://jobs.eu.lever.co/example-ai/{LEVER_ID}", ("lever", "example-ai")),
        (f"https://jobs.ashbyhq.com/ExampleAI/{ASHBY_ID}", ("ashby", "ExampleAI")),
        (
            "https://jobs.smartrecruiters.com/ExampleAI/743999-ml-engineer",
            ("smartrecruiters", "ExampleAI"),
        ),
        ("https://careers.smartrecruiters.com/ExampleAI", ("smartrecruiters", "ExampleAI")),
        ("https://apply.workable.com/example-ai/j/ABC123DEF4/", ("workable", "example-ai")),
        ("https://example-ai.jobs.personio.de/job/1234", ("personio", "example-ai")),
        ("https://example-ai.jobs.personio.com/", ("personio", "example-ai")),
    ],
)
def test_detect_ats_recognises_official_boards(url, expected):
    assert detect_ats(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://boards.greenhouse.io.evil.com/exampleai",
        "https://greenhouse.io/exampleai",
        "https://evil.com/boards.greenhouse.io/exampleai",
        "https://jobs.lever.co.attacker.net/example-ai",
        "https://example-ai.jobs.personio.de.attacker.com/",
        "https://boards.greenhouse.io/embed/job_board",
        "https://boards.greenhouse.io/",
        "https://user:pass@jobs.lever.co/example-ai",
        "https://jobs.lever.co:8443/example-ai",
        "ftp://jobs.lever.co/example-ai",
        "https://jobs.ashbyhq.com/../etc",
        "https://www.linkedin.com/jobs/view/1",
        "not a url",
    ],
)
def test_detect_ats_rejects_lookalikes_and_malformed_urls(url):
    assert detect_ats(url) is None


def test_lever_region_is_reported():
    assert detect_ats_details(f"https://jobs.eu.lever.co/example-ai/{LEVER_ID}")["region"] == "eu"
    assert detect_ats_details(f"https://jobs.lever.co/example-ai/{LEVER_ID}")["region"] == "global"


def test_extract_posting_id():
    assert (
        extract_posting_id("greenhouse", "https://boards.greenhouse.io/x/jobs/4012345") == "4012345"
    )
    assert (
        extract_posting_id("greenhouse", "https://www.example.ai/careers?gh_jid=4012345")
        == "4012345"
    )
    assert extract_posting_id("lever", f"https://jobs.lever.co/x/{LEVER_ID}/apply") == LEVER_ID
    assert extract_posting_id("ashby", f"https://jobs.ashbyhq.com/X/{ASHBY_ID}") == ASHBY_ID
    assert (
        extract_posting_id("workable", "https://apply.workable.com/x/j/ABC123DEF4/") == "ABC123DEF4"
    )
    assert (
        extract_posting_id("smartrecruiters", "https://jobs.smartrecruiters.com/X/743999-ml")
        == "743999"
    )
    assert extract_posting_id("personio", "https://x.jobs.personio.de/job/1234") == "1234"
    assert extract_posting_id("lever", "https://jobs.lever.co/x") == ""


def _status_error(code: int, url: str = "https://api.example/x") -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError(
        str(code), request=request, response=httpx.Response(code, request=request)
    )


def _patch_client(monkeypatch, *, json=None, text=None, error=None):
    calls: list[str] = []

    async def fake_json(self, url, *, params=None):
        calls.append(url)
        if error is not None:
            raise error
        return json

    async def fake_text(self, url, *, params=None):
        calls.append(url)
        if error is not None:
            raise error
        return text

    monkeypatch.setattr(ats._AtsClient, "_get_json", fake_json)
    monkeypatch.setattr(ats._AtsClient, "_get_text", fake_text)
    return calls


@pytest.mark.asyncio
async def test_verify_greenhouse_open_closed_and_unknown(monkeypatch):
    url = "https://boards.greenhouse.io/exampleai/jobs/4012345"
    calls = _patch_client(monkeypatch, json={"id": 4012345, "title": "ML Engineer"})
    opened = await verify_vacancy("greenhouse", "exampleai", url)
    assert opened["status"] == "open"
    assert calls == ["https://boards-api.greenhouse.io/v1/boards/exampleai/jobs/4012345"]

    _patch_client(monkeypatch, error=_status_error(404))
    assert (await verify_vacancy("greenhouse", "exampleai", url))["status"] == "closed"

    _patch_client(monkeypatch, error=_status_error(503))
    assert (await verify_vacancy("greenhouse", "exampleai", url))["status"] == "unknown"

    _patch_client(monkeypatch, error=httpx.ConnectError("offline"))
    network = await verify_vacancy("greenhouse", "exampleai", url)
    assert network["status"] == "unknown"
    assert network["checked_at"]


@pytest.mark.asyncio
async def test_verify_lever_uses_eu_endpoint_and_404_closes(monkeypatch):
    url = f"https://jobs.eu.lever.co/example-ai/{LEVER_ID}"
    calls = _patch_client(monkeypatch, error=_status_error(404))
    result = await verify_vacancy("lever", "example-ai", url)
    assert result["status"] == "closed"
    assert calls == [f"https://api.eu.lever.co/v0/postings/example-ai/{LEVER_ID}"]


@pytest.mark.asyncio
async def test_verify_ashby_board_listing(monkeypatch):
    url = f"https://jobs.ashbyhq.com/ExampleAI/{ASHBY_ID}"
    _patch_client(
        monkeypatch,
        json={"jobs": [{"id": ASHBY_ID, "jobUrl": url}]},
    )
    assert (await verify_vacancy("ashby", "ExampleAI", url))["status"] == "open"

    _patch_client(monkeypatch, json={"jobs": [{"id": "other", "jobUrl": "https://x"}]})
    assert (await verify_vacancy("ashby", "ExampleAI", url))["status"] == "closed"

    # Without a posting id there is nothing to match, so the result stays unknown.
    _patch_client(monkeypatch, json={"jobs": []})
    assert (await verify_vacancy("ashby", "ExampleAI", "https://jobs.ashbyhq.com/ExampleAI"))[
        "status"
    ] == "unknown"


@pytest.mark.asyncio
async def test_verify_workable_and_personio(monkeypatch):
    _patch_client(monkeypatch, json={"jobs": [{"shortcode": "ABC123DEF4"}]})
    assert (
        await verify_vacancy(
            "workable", "example-ai", "https://apply.workable.com/example-ai/j/ABC123DEF4/"
        )
    )["status"] == "open"

    _patch_client(
        monkeypatch,
        text="<workzag-jobs><position><id>99</id><name>AI</name></position></workzag-jobs>",
    )
    assert (
        await verify_vacancy(
            "personio", "example-ai", "https://example-ai.jobs.personio.de/job/1234"
        )
    )["status"] == "closed"


@pytest.mark.asyncio
async def test_verify_without_posting_id_is_unknown_not_closed(monkeypatch):
    calls = _patch_client(monkeypatch, error=_status_error(404))
    result = await verify_vacancy(
        "greenhouse", "exampleai", "https://boards.greenhouse.io/exampleai"
    )
    assert result["status"] == "unknown"
    assert calls == []


@pytest.mark.asyncio
async def test_fetch_greenhouse_questions_normalizes_fields(monkeypatch):
    calls: list[tuple[str, dict | None]] = []

    async def fake_json(self, url, *, params=None):
        calls.append((url, params))
        return {
            "id": 4012345,
            "questions": [
                {
                    "label": "First Name",
                    "required": True,
                    "fields": [{"name": "first_name", "type": "input_text", "values": []}],
                },
                {
                    "label": "Resume/CV",
                    "required": True,
                    "fields": [{"name": "resume", "type": "input_file", "values": []}],
                },
                {
                    "label": "Are you able to work from India?",
                    "required": False,
                    "fields": [
                        {
                            "name": "question_1",
                            "type": "multi_value_single_select",
                            "values": [{"label": "Yes", "value": 1}, {"label": "No", "value": 0}],
                        }
                    ],
                },
            ],
        }

    monkeypatch.setattr(ats._AtsClient, "_get_json", fake_json)

    questions = await fetch_greenhouse_questions("exampleai", "4012345")

    assert calls == [
        ("https://boards-api.greenhouse.io/v1/boards/exampleai/jobs/4012345", {"questions": "true"})
    ]
    assert [question["name"] for question in questions] == ["first_name", "resume", "question_1"]
    assert questions[1]["type"] == "input_file" and questions[1]["required"] is True
    assert questions[2]["options"] == ["Yes", "No"]
    assert await fetch_greenhouse_questions("bad/slug", "1") == []
    assert await fetch_greenhouse_questions("exampleai", "not-a-number") == []


@pytest.mark.asyncio
async def test_find_official_posting_requires_exact_title_on_employer_board(monkeypatch):
    from job_hunter.sources import ats

    async def fake_status(client, url, *, params=None, text=False):
        if url == "https://boards-api.greenhouse.io/v1/boards/acmeai/jobs":
            return 200, {"jobs": [
                {"title": "Senior Platform Engineer", "absolute_url": "https://boards.greenhouse.io/acmeai/jobs/1"},
                {"title": "Machine Learning Engineer (L3)", "absolute_url": "https://boards.greenhouse.io/acmeai/jobs/2"},
            ]}
        return 404, None

    monkeypatch.setattr(ats, "_status_of", fake_status)
    assert ats.candidate_board_slugs("Acme AI, Inc.") == ["acmeai", "acme-ai"]
    found = await ats.find_official_posting("Acme AI, Inc.", "Machine Learning Engineer (L3)")
    assert found["provider"] == "greenhouse" and found["slug"] == "acmeai"
    assert found["application_url"] == "https://boards.greenhouse.io/acmeai/jobs/2"
    assert await ats.find_official_posting("Acme AI", "Data Scientist") is None
    assert await ats.find_official_posting("Unknown Co", "Machine Learning Engineer") is None
