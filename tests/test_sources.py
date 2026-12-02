from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from job_hunter.sources.api_sources import (
    HackerNewsHiringSource,
    PersonioBoardSource,
    StartupJobsSource,
    WorkableBoardSource,
    _arbeitnow,
    _remotive,
    configured_sources,
)


@pytest.mark.asyncio
async def test_startup_jobs_rss_keeps_canonical_source_and_attribution(monkeypatch):
    source = StartupJobsSource()
    monkeypatch.setattr(
        source,
        "_get_text",
        AsyncMock(
            return_value="""<rss><channel><item>
              <title>Machine Learning Engineer at Example AI</title>
              <link>https://startup.jobs/machine-learning-engineer-example-ai</link>
              <guid>listing-7</guid><description><![CDATA[Build ML systems]]></description>
              <category>Artificial Intelligence</category>
            </item><item>
              <title>Staff Software Engineer at Example Cloud</title>
              <link>https://startup.jobs/staff-software-engineer-example-cloud</link>
              <guid>listing-8</guid><description><![CDATA[Maintain cloud infrastructure]]></description>
            </item></channel></rss>"""
        ),
    )

    result = await source.fetch(10)

    assert result.error == ""
    assert len(result.jobs) == 1
    job = result.jobs[0]
    assert job.company == "Example AI"
    assert job.title == "Machine Learning Engineer"
    assert str(job.source_url) == "https://startup.jobs/machine-learning-engineer-example-ai"
    assert job.application_url == ""
    assert "attribution" in job.metadata


@pytest.mark.asyncio
async def test_hacker_news_keeps_only_top_level_ai_posts(monkeypatch):
    source = HackerNewsHiringSource()
    hiring_month = datetime.now(UTC).strftime("%B %Y")
    monkeypatch.setattr(
        source,
        "_get_json",
        AsyncMock(
            side_effect=[
                {
                    "hits": [
                        {"objectID": "999", "title": "Ask HN: How is hiring right now?"},
                        {
                            "objectID": "123",
                            "title": f"Ask HN: Who is hiring? ({hiring_month})",
                        },
                    ]
                },
                {
                    "hits": [
                        {
                            "objectID": "456",
                            "parent_id": "123",
                            "created_at": "2026-11-01T00:00:00Z",
                            "comment_text": '<p>Example AI | ML Engineer | India | Remote</p><p>Apply: email your CV to careers@example.ai</p><p>Role and apply: <a href="https://example.ai/careers/ml-engineer">Example AI careers</a></p>',
                        },
                        {
                            "objectID": "789",
                            "parent_id": "456",
                            "comment_text": "A nested discussion about AI",
                        },
                        {
                            "objectID": "900",
                            "parent_id": "123",
                            "comment_text": "Example Co | Accountant | India",
                        },
                    ]
                },
            ]
        ),
    )

    result = await source.fetch(100)

    assert result.error == ""
    assert len(result.jobs) == 1
    job = result.jobs[0]
    assert job.company == "Example AI"
    assert job.title == "ML Engineer"
    assert str(job.source_url) == "https://news.ycombinator.com/item?id=456"
    assert job.application_url == "https://example.ai/careers/ml-engineer"
    assert str(job.company_url) == "https://example.ai/"
    assert job.metadata["recruiting_email"] == "careers@example.ai"
    assert job.metadata["company_url_evidence_type"] == "employer_named_hiring_link"


def test_hacker_news_company_research_rejects_job_board_and_unmatched_hosts():
    from job_hunter.sources.api_sources import _explicit_employer_hiring_link

    assert _explicit_employer_hiring_link(
        '<p>Apply here: <a href="https://jobs.lever.co/example-ai/123">role</a></p>',
        "Example AI",
    ) == ("", "")
    assert _explicit_employer_hiring_link(
        "Example AI | Role and apply: https://other-company.com/careers/ml",
        "Example AI",
    ) == ("", "")


@pytest.mark.asyncio
async def test_workable_public_jobs_keep_employer_application_destination(monkeypatch):
    source = WorkableBoardSource("example-ai", "Example AI", company_url="https://www.example.ai")
    monkeypatch.setattr(
        source,
        "_get_json",
        AsyncMock(
            return_value={
                "jobs": [
                    {
                        "id": "job-1",
                        "title": "ML Engineer",
                        "state": "published",
                        "url": "https://example-ai.workable.com/jobs/job-1",
                        "application_url": "https://example-ai.workable.com/jobs/job-1/candidates/new",
                        "location": {
                            "location_str": "Remote; India",
                            "country": "India",
                            "telecommuting": True,
                        },
                        "description": "Build machine learning products",
                    },
                    {"id": "job-2", "title": "Closed role", "state": "closed"},
                ]
            }
        ),
    )

    result = await source.fetch(10)

    assert result.error == ""
    assert len(result.jobs) == 1
    job = result.jobs[0]
    assert job.company == "Example AI"
    assert job.country == "India"
    assert job.remote_type == "remote"
    assert str(job.source_url) == "https://example-ai.workable.com/jobs/job-1"
    assert job.application_url == "https://example-ai.workable.com/jobs/job-1/candidates/new"
    assert str(job.company_url) == "https://www.example.ai"


@pytest.mark.asyncio
async def test_personio_xml_feed_preserves_official_source_without_guessing_apply_url(monkeypatch):
    source = PersonioBoardSource("example-ai", "Example AI", company_url="https://www.example.ai")
    monkeypatch.setattr(
        source,
        "_get_text",
        AsyncMock(
            return_value="""<workzag-jobs><position>
              <id>13</id><office>Remote; India</office><department>AI</department>
              <name>AI Engineer</name><employmentType>permanent</employmentType>
              <seniority>experienced</seniority><schedule>full-time</schedule>
              <createdAt>2026-12-01T10:00:00+01:00</createdAt>
              <jobDescriptions><jobDescription><name>Role</name>
                <value><![CDATA[Build <b>AI systems</b> remotely]]></value>
              </jobDescription></jobDescriptions>
            </position></workzag-jobs>"""
        ),
    )

    result = await source.fetch(10)

    assert result.error == ""
    assert len(result.jobs) == 1
    job = result.jobs[0]
    assert job.title == "AI Engineer"
    assert job.company == "Example AI"
    assert "AI systems" in job.description
    assert str(job.source_url) == "https://example-ai.jobs.personio.de"
    assert job.application_url == ""
    assert str(job.company_url) == "https://www.example.ai"


def test_configured_ats_subdomain_rejects_url_components():
    with pytest.raises(ValueError):
        WorkableBoardSource("https://example.ai", "Example AI")


def test_configured_sources_loads_workable_and_personio_boards(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "job_hunter.sources.api_sources.get_settings",
        lambda: SimpleNamespace(
            source_boards_json=(
                '{"workable":[{"slug":"example-ai","company":"Example AI",'
                '"company_url":"https://www.example.ai"}],'
                '"personio":[{"slug":"example-labs","company":"Example Labs",'
                '"company_url":"https://www.examplelabs.ai"},'
                '{"slug":"https://bad.url","company":"Invalid"}]}'
            ),
            private_data_dir=tmp_path,
        ),
    )

    sources = configured_sources(["workable", "personio"])

    assert [source.name for source in sources] == ["workable", "personio"]
    assert sources[0].subdomain == "example-ai"
    assert sources[1].subdomain == "example-labs"
    assert sources[0].company_url == "https://www.example.ai"
    assert sources[1].company_url == "https://www.examplelabs.ai"


def test_aggregator_listing_urls_are_not_treated_as_employer_application_urls():
    remotive = _remotive(
        {
            "id": 7,
            "title": "ML Engineer",
            "company_name": "Example AI",
            "url": "https://remotive.com/remote-jobs/example/role-7",
        }
    )
    arbeitnow_without_apply_url = _arbeitnow(
        {
            "slug": "role-8",
            "title": "AI Engineer",
            "company_name": "Example Labs",
            "url": "https://www.arbeitnow.com/jobs/role-8",
        }
    )
    arbeitnow_with_apply_url = _arbeitnow(
        {
            "slug": "role-9",
            "title": "AI Engineer",
            "company_name": "Example Labs",
            "url": "https://www.arbeitnow.com/jobs/role-9",
            "apply_url": "https://careers.example.ai/role-9",
        }
    )

    assert remotive is not None and remotive.application_url == ""
    assert (
        arbeitnow_without_apply_url is not None
        and arbeitnow_without_apply_url.application_url == ""
    )
    assert arbeitnow_with_apply_url is not None
    assert arbeitnow_with_apply_url.application_url == "https://careers.example.ai/role-9"
