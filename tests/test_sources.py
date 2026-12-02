from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from job_hunter.sources.api_sources import (
    HackerNewsHiringSource,
    StartupJobsSource,
    _arbeitnow,
    _remotive,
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
                            "comment_text": "<p>Example AI | ML Engineer | India | Remote</p><p>Apply: email your CV to careers@example.ai</p>",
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
    assert job.application_url == ""
    assert job.metadata["recruiting_email"] == "careers@example.ai"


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
