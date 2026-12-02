from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator


class EligibilityStatus(StrEnum):
    CONFIRMED_REMOTE_INDIA = "CONFIRMED_REMOTE_INDIA"
    CONFIRMED_INTERNATIONAL_CONTRACTOR = "CONFIRMED_INTERNATIONAL_CONTRACTOR"
    CONFIRMED_INDIA_EOR = "CONFIRMED_INDIA_EOR"
    REJECTED_COUNTRY_RESTRICTION = "REJECTED_COUNTRY_RESTRICTION"
    REJECTED_RELOCATION = "REJECTED_RELOCATION"
    UNKNOWN_REQUIRES_INVESTIGATION = "UNKNOWN_REQUIRES_INVESTIGATION"


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    NEEDS_RESEARCH = "needs_research"
    FAILED = "failed"
    RETRYING = "retrying"


class AgentTaskMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: UUID = Field(default_factory=uuid4)
    correlation_id: UUID = Field(default_factory=uuid4)
    job_id: int | None = None
    source_agent: str = "orchestrator"
    target_agent: str
    task_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    attempt: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class AgentOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: TaskStatus
    data: dict[str, Any] = Field(default_factory=dict)
    evidence: list[dict[str, str]] = Field(default_factory=list)
    reason: str = ""
    request_agent: str | None = None
    request_payload: dict[str, Any] = Field(default_factory=dict)


class JobInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source: str
    source_job_id: str = ""
    title: str = Field(min_length=1, max_length=300)
    company: str = Field(min_length=1, max_length=300)
    location: str = ""
    country: str = ""
    remote_type: str = "unknown"
    job_type: str = ""
    language: str = ""
    description: str = ""
    source_url: HttpUrl | str
    application_url: HttpUrl | str = ""
    company_url: HttpUrl | str = ""
    posted_at: datetime | None = None
    industry: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class JobSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    source: str
    title: str
    company: str
    location: str
    country: str
    remote_type: str
    company_size: int | None
    company_stage: str
    eligibility_status: str
    eligibility_reason: str
    quality_status: str
    score: int
    score_breakdown: dict[str, Any]
    status: str
    source_url: str
    application_url: str


class ScanRequest(BaseModel):
    sources: list[str] = Field(
        default_factory=lambda: [
            "startupjobs",
            "hackernews",
            "jobicy",
            "remotive",
            "arbeitnow",
            "greenhouse",
            "lever",
            "ashby",
            "smartrecruiters",
            "workable",
            "personio",
        ]
    )
    limit_per_source: int = Field(default=100, ge=1, le=100)

    @field_validator("sources")
    @classmethod
    def validate_sources(cls, value: list[str]) -> list[str]:
        normalized = list(dict.fromkeys(item.strip().casefold() for item in value if item.strip()))
        if not normalized:
            raise ValueError("Choose at least one supported public job source.")
        blocked = {"linkedin", "indeed"}
        if blocked.intersection(normalized):
            raise ValueError("LinkedIn and Indeed are permanently excluded from automation.")
        supported = {
            "jobicy",
            "remotive",
            "arbeitnow",
            "startupjobs",
            "hackernews",
            "greenhouse",
            "lever",
            "ashby",
            "smartrecruiters",
            "workable",
            "personio",
        }
        unknown = sorted(set(normalized) - supported)
        if unknown:
            raise ValueError(f"Unsupported sources: {', '.join(unknown)}.")
        return normalized


class ScanResponse(BaseModel):
    run_id: UUID
    discovered: int
    inserted: int
    updated: int
    eligible: int
    rejected: int
    needs_review: int
    source_errors: dict[str, str]
    started_at: datetime
    completed_at: datetime


class SafetyControls(BaseModel):
    dry_run: bool = True
    auto_submit_enabled: bool = False
    email_send_enabled: bool = False
    contact_form_submit_enabled: bool = False
    follow_up_send_enabled: bool = False
    emergency_stop: bool = False


class ApplicationReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["reviewed", "dismissed"]
