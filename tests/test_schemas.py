import pytest
from pydantic import ValidationError

from job_hunter.schemas import ScanRequest


def test_scan_request_normalizes_and_deduplicates_sources():
    request = ScanRequest(sources=["Jobicy", "jobicy", "remotive"], limit_per_source=25)
    assert request.sources == ["jobicy", "remotive"]


@pytest.mark.parametrize("blocked", ["linkedin", "indeed"])
def test_scan_request_blocks_social_and_restricted_platforms(blocked: str):
    with pytest.raises(ValidationError):
        ScanRequest(sources=[blocked])


def test_scan_request_rejects_unknown_sources():
    with pytest.raises(ValidationError):
        ScanRequest(sources=["example-board"])


def test_scan_request_accepts_free_public_feeds():
    request = ScanRequest(sources=["StartupJobs", "HackerNews"], limit_per_source=100)
    assert request.sources == ["startupjobs", "hackernews"]
