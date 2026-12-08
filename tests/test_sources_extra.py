from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from job_hunter.sources.api_sources import (
    HackerNewsHiringSource,
    JobicySource,
    StartupJobsSource,
    configured_sources,
    employer_homepage,
)
from job_hunter.sources.extra_sources import (
    HimalayasSource,
    RemoteOKSource,
    WeWorkRemotelySource,
    WorkingNomadsSource,
)
from job_hunter.sources.registry import NOT_IMPLEMENTED_SOURCES, SOURCE_REGISTRY


def _himalayas_row(guid: str, restrictions: list[str], title: str = "ML Engineer") -> dict:
    return {
        "title": title,
        "excerpt": "Build ML systems",
        "companyName": "Example AI",
        "companySlug": "example-ai",
        "employmentType": "Full Time",
        "seniority": ["Entry-level"],
        "locationRestrictions": restrictions,
        "timezoneRestrictions": [5.5],
        "categories": ["Machine-Learning"],
        "description": "<p>Build <b>machine learning</b> systems.</p>",
        "pubDate": "1796144573",
        "expiryDate": "1799688735",
        "applicationLink": f"https://himalayas.app/companies/example-ai/jobs/{guid}?utm_source=api",
        "guid": f"https://himalayas.app/companies/example-ai/jobs/{guid}",
    }


@pytest.mark.asyncio
async def test_himalayas_maps_eligibility_hints_and_never_uses_listing_as_apply_url(monkeypatch):
    source = HimalayasSource()
    monkeypatch.setattr("job_hunter.sources.extra_sources.asyncio.sleep", AsyncMock())
    responses = [
        {
            "jobs": [
                _himalayas_row("india-role", ["India"]),
                _himalayas_row("worldwide-role", []),
                _himalayas_row("eu-role", ["Germany", "France"]),
            ]
        },
        # A later query repeats a listing; it must be deduplicated by guid.
        {"jobs": [_himalayas_row("india-role", ["India"])]},
    ] + [{"jobs": []}] * 10
    fetch = AsyncMock(side_effect=responses)
    monkeypatch.setattr(source, "_get_json", fetch)

    result = await source.fetch(100)

    assert result.error == ""
    assert result.method.startswith("public JSON API")
    assert [job.metadata["eligibility_hint"] for job in result.jobs] == [
        "india_listed",
        "worldwide_no_restriction",
        "restricted_excludes_india",
    ]
    india, worldwide, europe = result.jobs
    assert india.location == "Remote (India)" and india.country == "India"
    assert worldwide.country == "Worldwide"
    assert europe.location == "Germany, France" and europe.country == "Germany"
    assert all(job.application_url == "" for job in result.jobs)
    assert india.metadata["attribution"] == "Himalayas"
    assert india.metadata["location_restrictions"] == ["India"]
    assert india.metadata["seniority"] == ["Entry-level"]
    assert india.metadata["company_slug"] == "example-ai"
    assert india.posted_at == datetime.fromtimestamp(1796144573, UTC)
    assert "machine learning" in india.description
    first_call = fetch.await_args_list[0]
    assert first_call.kwargs["params"]["country"] == "India"


@pytest.mark.asyncio
async def test_remoteok_skips_legal_notice_and_redirect_apply_urls(monkeypatch):
    source = RemoteOKSource()
    monkeypatch.setattr(
        source,
        "_get_json",
        AsyncMock(
            return_value=[
                {"last_updated": 1, "legal": "Please link back to Remote OK."},
                {
                    "id": "1",
                    "company": "Example AI",
                    "position": "Machine Learning Engineer",
                    "tags": ["ai", "python"],
                    "description": "<p>Train models</p>",
                    "location": "Worldwide",
                    "apply_url": "https://remoteOK.com/remote-jobs/example-1",
                    "url": "https://remoteOK.com/remote-jobs/example-1",
                    "date": "2026-12-01T03:20:47+00:00",
                },
                {
                    "id": "2",
                    "company": "Example Labs",
                    "position": "LLM Engineer",
                    "tags": ["llm"],
                    "description": "Build LLM apps",
                    "location": "India",
                    "apply_url": "https://careers.examplelabs.ai/llm",
                    "url": "https://remoteok.com/remote-jobs/example-2",
                },
                {
                    "id": "3",
                    "company": "Example Bank",
                    "position": "Accountant",
                    "tags": ["finance"],
                    "url": "https://remoteok.com/remote-jobs/example-3",
                },
            ]
        ),
    )

    result = await source.fetch(100)

    assert result.error == ""
    assert result.raw_count == 3
    assert [job.title for job in result.jobs] == ["Machine Learning Engineer", "LLM Engineer"]
    assert result.jobs[0].application_url == ""
    assert result.jobs[1].application_url == "https://careers.examplelabs.ai/llm"
    assert result.jobs[0].metadata["attribution"] == "Remote OK"
    assert str(result.jobs[0].source_url).casefold().startswith("https://remoteok.com/")


@pytest.mark.asyncio
async def test_weworkremotely_rss_parses_company_title_region_and_verified_employer_url(
    monkeypatch,
):
    source = WeWorkRemotelySource()
    source.feeds = ("https://weworkremotely.com/categories/remote-programming-jobs.rss",)
    feed = """<rss><channel>
      <item>
        <title>Example AI: Machine Learning Engineer</title>
        <region>Anywhere in the World</region>
        <category>Programming</category>
        <description><![CDATA[<p><strong>Headquarters:</strong> Bengaluru
          <br /><strong>URL:</strong> <a href="https://www.example.ai">https://www.example.ai</a></p>
          <p>We build machine learning products.</p>]]></description>
        <pubDate>Wed, 11 Nov 2026 17:01:11 +0000</pubDate>
        <guid>https://weworkremotely.com/remote-jobs/example-ai-ml-engineer</guid>
        <link>https://weworkremotely.com/remote-jobs/example-ai-ml-engineer</link>
      </item>
      <item>
        <title>Other Co: Senior AI Engineer</title>
        <region>USA Only</region>
        <description><![CDATA[<p><strong>URL:</strong> <a href="https://unrelated.example.com">x</a></p>
          <p>Work on AI.</p>]]></description>
        <guid>https://weworkremotely.com/remote-jobs/other-co-ai</guid>
        <link>https://weworkremotely.com/remote-jobs/other-co-ai</link>
      </item>
      <item>
        <title>Shop Co: Customer Support Agent</title>
        <description>Answer customer emails</description>
        <guid>https://weworkremotely.com/remote-jobs/shop-co-support</guid>
        <link>https://weworkremotely.com/remote-jobs/shop-co-support</link>
      </item>
    </channel></rss>"""
    monkeypatch.setattr(source, "_get_text", AsyncMock(return_value=feed))

    result = await source.fetch(100)

    assert result.error == ""
    assert result.raw_count == 3
    assert [(job.company, job.title) for job in result.jobs] == [
        ("Example AI", "Machine Learning Engineer"),
        ("Other Co", "Senior AI Engineer"),
    ]
    first, second = result.jobs
    assert first.location == "Anywhere in the World"
    assert str(first.company_url) == "https://www.example.ai/"
    assert first.metadata["company_url_evidence_type"] == "employer_website_listed_on_aggregator"
    # The listed URL does not match the employer name, so it is not trusted.
    assert second.company_url == ""
    assert first.application_url == ""


@pytest.mark.asyncio
async def test_weworkremotely_reports_error_only_when_every_feed_fails(monkeypatch):
    source = WeWorkRemotelySource()
    monkeypatch.setattr("job_hunter.sources.extra_sources.asyncio.sleep", AsyncMock())
    monkeypatch.setattr(source, "_get_text", AsyncMock(side_effect=httpx.ConnectError("down")))

    result = await source.fetch(10)

    assert result.jobs == []
    assert "ConnectError" in result.error


@pytest.mark.asyncio
async def test_workingnomads_filters_to_ai_roles(monkeypatch):
    source = WorkingNomadsSource()
    monkeypatch.setattr(
        source,
        "_get_json",
        AsyncMock(
            return_value=[
                {
                    "url": "https://www.workingnomads.com/job/go/1/",
                    "title": "Machine Learning Engineer",
                    "description": "<p>Ship models</p>",
                    "company_name": "Example AI",
                    "category_name": "Development",
                    "tags": "python,machine learning",
                    "location": "EU, India, Singapore",
                    "pub_date": "2026-11-27T11:15:47-05:00",
                },
                {
                    "url": "https://www.workingnomads.com/job/go/2/",
                    "title": "Sales Manager",
                    "description": "Sell",
                    "company_name": "Example Sales",
                    "category_name": "Sales",
                    "tags": "sales",
                    "location": "USA",
                },
            ]
        ),
    )

    result = await source.fetch(100)

    assert result.raw_count == 2
    assert len(result.jobs) == 1
    job = result.jobs[0]
    assert job.location == "EU, India, Singapore"
    assert job.remote_type == "remote"
    assert job.application_url == ""
    assert job.metadata["attribution"] == "Working Nomads"


@pytest.mark.asyncio
async def test_startup_jobs_reads_trailing_location_line(monkeypatch):
    source = StartupJobsSource()
    monkeypatch.setattr(
        source,
        "_get_text",
        AsyncMock(
            return_value="""<rss><channel><item>
              <title>Machine Learning Engineer at Example AI</title>
              <link>https://startup.jobs/ml-engineer-example-ai</link>
              <guid>listing-1</guid>
              <description><![CDATA[Build ML systems for clinics.

Remote, India · ₹20,00,000 – ₹30,00,000 per year]]></description>
            </item><item>
              <title>AI Engineer at Example Two</title>
              <link>https://startup.jobs/ai-engineer-example-two</link>
              <guid>listing-2</guid>
              <description><![CDATA[Build AI agents.

Remote, California, U.S.]]></description>
            </item><item>
              <title>LLM Engineer at Example Three</title>
              <link>https://startup.jobs/llm-engineer-example-three</link>
              <guid>listing-3</guid>
              <description><![CDATA[Build LLM evaluation tooling for our customers worldwide.]]></description>
            </item></channel></rss>"""
        ),
    )

    result = await source.fetch(10)

    india, california, unknown = result.jobs
    assert india.location == "Remote, India" and india.country == "India"
    assert india.remote_type == "remote"
    assert india.metadata["salary_text"].startswith("₹20,00,000")
    assert "Remote, India" in india.description
    assert california.location == "Remote, California, U.S." and california.country == "U.S."
    assert unknown.location == "Remote; geography unspecified" and unknown.country == ""


@pytest.mark.asyncio
async def test_hacker_news_skips_seeking_work_and_cleans_company_and_location(monkeypatch):
    source = HackerNewsHiringSource()
    month = datetime.now(UTC).strftime("%B %Y")
    monkeypatch.setattr(
        source,
        "_get_json",
        AsyncMock(
            side_effect=[
                {"hits": [{"objectID": "1", "title": f"Ask HN: Who is hiring? ({month})"}]},
                {
                    "hits": [
                        {
                            "objectID": "10",
                            "parent_id": "1",
                            "comment_text": "SEEKING WORK | Remote | Python, PyTorch, LLMs, RAG",
                        },
                        {
                            "objectID": "11",
                            "parent_id": "1",
                            "comment_text": (
                                "<p>Distru ( https://www.distru.com ) | Python, PyTorch, AWS, "
                                "Kubernetes | Senior Machine Learning Engineer | Remote (US)</p>"
                                "<p>We build AI for supply chains.</p>"
                            ),
                        },
                        {
                            "objectID": "12",
                            "parent_id": "1",
                            "comment_text": (
                                "ML6 | AI Engineer | Python, TensorFlow, PyTorch, GCP, AWS"
                                "<p>Apply at our site</p>"
                            ),
                        },
                    ]
                },
            ]
        ),
    )

    result = await source.fetch(100)

    assert result.raw_count == 3
    assert [job.company for job in result.jobs] == ["Distru", "ML6"]
    distru, ml6 = result.jobs
    assert distru.title == "Senior Machine Learning Engineer"
    assert distru.location == "Remote (US)"
    assert ml6.title == "AI Engineer"
    assert ml6.location == ""


@pytest.mark.asyncio
async def test_rate_limit_is_recorded_on_the_result(monkeypatch):
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"jobs": []})

    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("job_hunter.sources.api_sources.httpx.AsyncClient", client_factory)
    monkeypatch.setattr("job_hunter.sources.api_sources.asyncio.sleep", AsyncMock())

    result = await JobicySource().fetch(5)

    assert result.error == ""
    assert result.rate_limited is True
    assert result.method == "public JSON API"
    assert calls["count"] == 2


def test_configured_sources_merges_discovered_boards_and_configured_wins(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "job_hunter.sources.api_sources.get_settings",
        lambda: SimpleNamespace(
            source_boards_json=(
                '{"greenhouse":[{"slug":"example-ai","company":"Example AI",'
                '"company_url":"https://www.example.ai"}]}'
            ),
            private_data_dir=tmp_path,
        ),
    )

    sources = configured_sources(
        ["greenhouse", "ashby", "himalayas"],
        discovered_boards={
            "greenhouse": [
                {"slug": "Example-AI", "company": "Wrong Name", "company_url": ""},
                {"slug": "other-co", "company": "Other Co", "company_url": ""},
            ],
            "ashby": [{"slug": "newco", "company": "NewCo"}],
        },
    )

    by_key = {
        (source.name, getattr(source, "board_token", getattr(source, "board_name", ""))): source
        for source in sources
    }
    assert ("himalayas", "") in by_key
    assert by_key[("greenhouse", "example-ai")].company_name == "Example AI"
    assert ("greenhouse", "other-co") in by_key
    assert ("greenhouse", "Example-AI") not in by_key
    assert ("ashby", "newco") in by_key
    # Backward compatible: names only.
    assert [source.name for source in configured_sources(["remoteok", "workingnomads"])] == [
        "remoteok",
        "workingnomads",
    ]


def test_employer_homepage_requires_name_match_and_rejects_job_boards():
    assert (
        employer_homepage("https://www.example.ai/about", "Example AI") == "https://www.example.ai/"
    )
    assert employer_homepage("https://himalayas.app/companies/example", "Example AI") == ""
    assert employer_homepage("https://other.dev", "Example AI") == ""
    assert employer_homepage("https://user:pw@example.ai", "Example AI") == ""


def test_registry_covers_every_supported_source():
    from job_hunter.schemas import SUPPORTED_SOURCES

    assert set(SUPPORTED_SOURCES) == set(SOURCE_REGISTRY)
    for source, meta in SOURCE_REGISTRY.items():
        assert meta["requires_key"] is (source == "adzuna")
        assert str(meta["docs_url"]).startswith("https://")
        assert meta["kind"] in {"aggregator", "ats", "community"}
    assert {"wellfound", "ycombinator", "jobpin", "seoulstart", "recruitee"} <= set(
        NOT_IMPLEMENTED_SOURCES
    )


def test_broad_board_relevance_needs_title_match_or_two_specific_terms():
    from job_hunter.sources.extra_sources import is_ai_listing

    assert is_ai_listing("Machine Learning Engineer")
    assert is_ai_listing("Backend Engineer", "Own PyTorch model training and fine-tuning.")
    assert not is_ai_listing("Senior Data Engineer", "Join our AI-powered fintech team.")
    assert not is_ai_listing("Account Executive", "We use machine learning in our product.")


def test_hn_title_fallback_skips_location_fields_and_flags_inferred_titles():
    from job_hunter.sources.api_sources import _hn_fields

    # No field names a role: the first field is used but flagged as an inferred title,
    # and the tech-stack field is never used as the location.
    assert _hn_fields("Small company | Seattle, LA | REMOTE (US) | Rust, Python, AWS, React") == (
        "Small company",
        "Seattle, LA",
        "REMOTE (US)",
        False,
    )
    company, title, location, from_role = _hn_fields(
        "Quiet Computing | SF, ONSITE | AI-native phone OS | Founding ML Engineer"
    )
    assert (company, title, location, from_role) == (
        "Quiet Computing",
        "Founding ML Engineer",
        "SF, ONSITE",
        True,
    )
    assert _hn_fields("SEEKING FREELANCER | Remote | ML") is None
