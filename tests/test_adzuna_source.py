"""Adzuna source adapter tests; all HTTP is mocked and all credentials are synthetic."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from job_hunter.agents import global_research
from job_hunter.config import Settings
from job_hunter.schemas import AgentTaskMessage, ScanRequest, TaskStatus
from job_hunter.sources import api_sources
from job_hunter.sources.api_sources import (
    ADZUNA_COUNTRIES,
    NON_EMPLOYER_HOSTS,
    AdzunaSource,
    configured_sources,
)
from job_hunter.sources.registry import SOURCE_REGISTRY

APP_ID = "local-test-app-id"
APP_KEY = "local-test-app-secret"
ADZUNA_REDIRECT = (
    "https://www.adzuna.com/jobs/land/ad/9001?app_id=local-test-app-id&app_key=local-test-app-secret"
    "&utm_source=api"
)


def _row(**overrides):
    row = {
        "id": "9001",
        "title": "Junior Machine Learning Engineer",
        "company": {"display_name": "Example AI"},
        "location": {"display_name": "Remote, India", "area": ["India", "All India"]},
        "description": "Remote role. Build machine learning and LLM systems.",
        "redirect_url": ADZUNA_REDIRECT,
        "created": "2026-12-07T12:00:00Z",
        "category": {"label": "IT Jobs", "tag": "it-jobs"},
        "contract_type": "contract",
        "contract_time": "full_time",
        "salary_min": 1000,
        "salary_max": 2000,
        "salary_is_predicted": 0,
    }
    return row | overrides


def _set_settings(monkeypatch, *, app_id=APP_ID, app_key=APP_KEY, attempts=1):
    monkeypatch.setattr(
        api_sources,
        "get_settings",
        lambda: SimpleNamespace(
            adzuna_app_id=app_id,
            adzuna_app_key=app_key,
            source_retry_attempts=attempts,
            source_timeout_seconds=5,
            source_boards_json="",
            private_data_dir=None,
        ),
    )


def _mock_http(monkeypatch, handler):
    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(api_sources.httpx, "AsyncClient", client_factory)


@pytest.mark.asyncio
async def test_adzuna_parses_jobs_as_credited_source_listings_not_employer_urls(monkeypatch):
    _set_settings(monkeypatch)
    source = AdzunaSource()
    source.countries = ("in",)
    seen_requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(200, json={"results": [_row()]})

    _mock_http(monkeypatch, handler)
    result = await source.fetch(limit=10)

    assert result.error == "" and result.rate_limited is False
    assert result.method == "Adzuna public Jobs Search API" and result.page_count == 1
    assert result.attribution == "Jobs by Adzuna" and result.raw_count == 1
    assert len(result.jobs) == 1
    job = result.jobs[0]
    assert (job.source, job.source_job_id, job.title, job.company) == (
        "adzuna", "9001", "Junior Machine Learning Engineer", "Example AI")
    assert job.location == "Remote, India" and job.country == "India"
    assert job.remote_type == "unknown"  # evidence is passed through; this adapter makes no eligibility decision
    assert job.job_type == "contract, full_time"
    assert job.description == "Remote role. Build machine learning and LLM systems."
    assert str(job.source_url) == "https://www.adzuna.com/jobs/land/ad/9001?utm_source=api"
    assert job.application_url == job.company_url == ""
    assert job.posted_at.isoformat() == "2026-12-07T12:00:00+00:00"
    assert job.industry == "IT Jobs"
    assert job.metadata["attribution"] == "Jobs by Adzuna"
    assert job.metadata["attribution_url"] == str(job.source_url)
    assert job.metadata["country_code"] == "in"
    assert all(secret not in str(job.source_url) for secret in (APP_ID, APP_KEY))

    request = seen_requests[0]
    assert request.url.path == "/v1/api/jobs/in/search/1"
    assert request.url.params["app_id"] == APP_ID and request.url.params["app_key"] == APP_KEY
    assert request.url.params["results_per_page"] == "10"
    assert request.url.params["what"] == "AI machine learning LLM remote"
    assert set(request.url.params) == {"app_id", "app_key", "results_per_page", "what"}


@pytest.mark.asyncio
async def test_adzuna_targets_india_and_international_countries_with_one_page_each(monkeypatch):
    _set_settings(monkeypatch)
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"results": []})

    _mock_http(monkeypatch, handler)
    result = await AdzunaSource().fetch(limit=100)

    assert tuple(ADZUNA_COUNTRIES) == ("in", "gb", "us", "de", "nl", "ca", "au", "sg")
    assert len(requests) == result.page_count == len(ADZUNA_COUNTRIES)
    assert {request.url.path.split("/")[-3] for request in requests} == set(ADZUNA_COUNTRIES)
    assert all(request.url.path.endswith("/search/1") for request in requests)


@pytest.mark.asyncio
async def test_adzuna_deduplicates_same_source_job_id_across_country_queries(monkeypatch):
    _set_settings(monkeypatch)
    source = AdzunaSource()
    source.countries = ("in", "gb")
    _mock_http(monkeypatch, lambda _request: httpx.Response(200, json={"results": [_row()]}))

    result = await source.fetch(limit=10)

    assert result.raw_count == 2 and result.page_count == 2
    assert len(result.jobs) == 1
    assert result.jobs[0].source_job_id == "9001"
    assert result.jobs[0].company == "Example AI" and result.jobs[0].title == "Junior Machine Learning Engineer"


@pytest.mark.asyncio
async def test_adzuna_credentials_are_redacted_from_request_errors(monkeypatch):
    _set_settings(monkeypatch)
    source = AdzunaSource()
    source.countries = ("in",)
    _mock_http(monkeypatch, lambda _request: httpx.Response(500, text="synthetic server error"))

    result = await source.fetch(limit=5)

    assert "HTTPStatusError" in result.error
    assert APP_ID not in result.error and APP_KEY not in result.error
    assert "app_id=[REDACTED]" in result.error and "app_key=[REDACTED]" in result.error


@pytest.mark.asyncio
async def test_adzuna_retries_429_with_bounded_retry_after_and_records_rate_limit(monkeypatch):
    _set_settings(monkeypatch, attempts=2)
    source = AdzunaSource()
    source.countries = ("in",)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"results": []})

    sleep = AsyncMock()
    monkeypatch.setattr(api_sources.asyncio, "sleep", sleep)
    _mock_http(monkeypatch, handler)
    result = await source.fetch(limit=5)

    assert result.error == "" and result.rate_limited is True
    assert calls == 2 and sleep.await_count == 1 and sleep.await_args.args == (0,)


@pytest.mark.asyncio
async def test_missing_credentials_skip_cleanly_and_global_health_does_not_fail(monkeypatch):
    _set_settings(monkeypatch, app_id="", app_key="")
    source = AdzunaSource()
    http = AsyncMock(side_effect=AssertionError("Must not make unauthenticated requests"))
    monkeypatch.setattr(source, "_get_json", http)
    result = await source.fetch(limit=10)

    assert result.error == "" and result.jobs == []
    assert result.skip_reason == "requires key" and http.await_count == 0
    assert result.method == "Adzuna public Jobs Search API"
    monkeypatch.setattr(global_research, "configured_sources", lambda _names, **_kwargs: [source])
    monkeypatch.setattr(
        global_research,
        "get_settings",
        lambda: SimpleNamespace(daily_job_target=10, source_max_concurrency=1),
    )
    outcome = await global_research.GlobalJobResearcher().execute(
        AgentTaskMessage(target_agent="GlobalJobResearcher", task_type="test", payload={"sources": ["adzuna"]})
    )
    assert outcome.status == TaskStatus.COMPLETED
    health = outcome.data["source_health"]["adzuna"]
    assert health["status"] == "requires key" and health["skip_reason"] == "requires key"
    assert health["error"] == ""


def test_adzuna_configuration_registry_and_non_employer_guard(monkeypatch):
    settings = Settings(_env_file=None)
    assert settings.adzuna_app_id == settings.adzuna_app_key == ""
    assert "adzuna" in settings.default_sources
    monkeypatch.setenv("ADZUNA_APP_ID", APP_ID)
    monkeypatch.setenv("ADZUNA_APP_KEY", APP_KEY)
    configured = Settings(_env_file=None)
    assert configured.adzuna_app_id == APP_ID and configured.adzuna_app_key == APP_KEY
    assert ScanRequest(sources=["adzuna"]).sources == ["adzuna"]
    assert SOURCE_REGISTRY["adzuna"]["requires_key"] is True
    assert SOURCE_REGISTRY["adzuna"]["kind"] == "aggregator"
    assert "adzuna.com" in NON_EMPLOYER_HOSTS
    assert "adzuna.co.uk" in NON_EMPLOYER_HOSTS
    assert api_sources.employer_homepage("https://www.adzuna.com/companies/example", "Adzuna") == ""


def test_configured_sources_includes_adzuna_without_reading_local_secret_files(monkeypatch, tmp_path):
    monkeypatch.setattr(
        api_sources,
        "get_settings",
        lambda: SimpleNamespace(source_boards_json="", private_data_dir=tmp_path),
    )
    sources = configured_sources(["adzuna"])
    assert len(sources) == 1 and isinstance(sources[0], AdzunaSource)
