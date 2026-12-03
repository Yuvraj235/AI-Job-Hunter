from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator


class EligibilityStatus(StrEnum):
    """India employment eligibility (Phase 2 taxonomy)."""

    ELIGIBLE_CONFIRMED = "ELIGIBLE_CONFIRMED"
    ELIGIBLE_CONTRACTOR = "ELIGIBLE_CONTRACTOR"
    ELIGIBLE_EOR = "ELIGIBLE_EOR"
    INELIGIBLE = "INELIGIBLE"
    UNKNOWN_REQUIRES_REVIEW = "UNKNOWN_REQUIRES_REVIEW"


ELIGIBLE_STATUSES = frozenset(
    {
        EligibilityStatus.ELIGIBLE_CONFIRMED.value,
        EligibilityStatus.ELIGIBLE_CONTRACTOR.value,
        EligibilityStatus.ELIGIBLE_EOR.value,
    }
)

#: Pre-Phase-2 values kept in older rows, exports and n8n summaries.
LEGACY_ELIGIBILITY = {
    "CONFIRMED_REMOTE_INDIA": EligibilityStatus.ELIGIBLE_CONFIRMED.value,
    "CONFIRMED_INTERNATIONAL_CONTRACTOR": EligibilityStatus.ELIGIBLE_CONTRACTOR.value,
    "CONFIRMED_INDIA_EOR": EligibilityStatus.ELIGIBLE_EOR.value,
    "REJECTED_COUNTRY_RESTRICTION": EligibilityStatus.INELIGIBLE.value,
    "REJECTED_RELOCATION": EligibilityStatus.INELIGIBLE.value,
    "UNKNOWN_REQUIRES_INVESTIGATION": EligibilityStatus.UNKNOWN_REQUIRES_REVIEW.value,
}


def normalize_eligibility(value: str | None) -> str:
    text = str(value or "").strip()
    if text in LEGACY_ELIGIBILITY:
        return LEGACY_ELIGIBILITY[text]
    try:
        return EligibilityStatus(text).value
    except ValueError:
        return EligibilityStatus.UNKNOWN_REQUIRES_REVIEW.value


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
    # Evidence items carry provenance (page type, role-level flag, confidence), not only strings.
    evidence: list[dict[str, Any]] = Field(default_factory=list)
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
    is_startup: bool | None = None
    eligibility_status: str
    eligibility_reason: str
    eligibility_confidence: float = 0.0
    quality_status: str
    score: int
    score_breakdown: dict[str, Any]
    status: str
    pipeline_status: str = "DISCOVERED"
    seniority: str = "unknown"
    min_years_required: int | None = None
    official_vacancy_status: str = "unknown"
    source_url: str
    application_url: str
    posted_at: datetime | None = None
    created_at: datetime | None = None


SUPPORTED_SOURCES = (
    "startupjobs",
    "hackernews",
    "jobicy",
    "remotive",
    "arbeitnow",
    "himalayas",
    "remoteok",
    "weworkremotely",
    "workingnomads",
    "greenhouse",
    "lever",
    "ashby",
    "smartrecruiters",
    "workable",
    "personio",
)


class ScanRequest(BaseModel):
    sources: list[str] = Field(default_factory=lambda: list(SUPPORTED_SOURCES))
    limit_per_source: int = Field(default=100, ge=1, le=100)
    # Older n8n exports send an explicit source list. When true, the configured default
    # sources (DISCOVERY_DEFAULT_SOURCES) are added so new adapters run without a re-import.
    include_default_sources: bool = True

    @field_validator("sources")
    @classmethod
    def validate_sources(cls, value: list[str]) -> list[str]:
        normalized = list(dict.fromkeys(item.strip().casefold() for item in value if item.strip()))
        if not normalized:
            raise ValueError("Choose at least one supported public job source.")
        blocked = {"linkedin", "indeed"}
        if blocked.intersection(normalized):
            raise ValueError("LinkedIn and Indeed are permanently excluded from automation.")
        supported = set(SUPPORTED_SOURCES)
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
    relocation_enabled: bool = False
    english_only: bool = True
    outbound_approval_required: bool = True


class ApplicationReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["reviewed", "dismissed"]


class ApprovalRequest(BaseModel):
    """A human decision recorded from the dashboard for one item and one action."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["application_submit", "email_send", "follow_up_send", "contact_form_submit"]
    decision: Literal["approved", "revoked"] = "approved"
    note: str = Field(default="", max_length=1000)


class PipelineStatusUpdate(BaseModel):
    """Manual outcome updates (interview, offer, rejection, closed) entered by the user."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["INTERVIEW", "OFFER", "REJECTED", "CLOSED", "SUBMITTED"]
    note: str = Field(default="", max_length=1000)
