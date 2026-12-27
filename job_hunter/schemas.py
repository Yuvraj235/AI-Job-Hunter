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
    source_attribution_url: str = ""
    application_url: str
    posted_at: datetime | None = None
    created_at: datetime | None = None


SUPPORTED_SOURCES = (
    "startupjobs",
    "hackernews",
    "jobicy",
    "remotive",
    "adzuna",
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
    assisted_submit_enabled: bool = False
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


class VerificationRequest(BaseModel):
    """Run the independent verifier for one packet. ``live`` records a verification an external
    action may rely on for 10 minutes; it never sends or submits anything itself."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["shadow", "live"] = "shadow"


class ShadowRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=20, ge=1, le=100)


class ShadowReviewRequest(BaseModel):
    """The owner's recorded review of one shadow decision (shadow-mode exit criteria)."""

    model_config = ConfigDict(extra="forbid")

    verification_id: int
    agrees_with_verdict: bool
    india_false_positive: bool = False
    unsupported_claim: bool = False
    note: str = Field(default="", max_length=1000)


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


# ----------------------------------------------------------------------------- Phase B
class PacketAnswersUpdate(BaseModel):
    """The owner's answers to a packet's employer questions (``_ats_form`` field names)."""

    model_config = ConfigDict(extra="forbid")

    answers: dict[str, str] = Field(default_factory=dict, max_length=100)
    #: Field names whose answer is also saved for reuse on later packets.
    remember: list[str] = Field(default_factory=list, max_length=100)


class AttemptReserveRequest(BaseModel):
    """Reserve the packet's single attempt slot for exactly the content the assistant loaded."""

    model_config = ConfigDict(extra="forbid")

    content_sha256: str = Field(min_length=64, max_length=64)


class AttemptTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reservation_token: str = Field(min_length=8, max_length=64)
    content_sha256: str = Field(default="", max_length=64)
    reason: str = Field(default="", max_length=500)


class AttemptOutcomeRequest(BaseModel):
    """The form assistant's report after the hand-off. It never records a submission: the
    assistant browser cannot send one (the owner submits in their own browser), so the current
    assistant always reports ``confirmation_detected=False``."""

    model_config = ConfigDict(extra="forbid")

    reservation_token: str = Field(min_length=8, max_length=64)
    confirmation_detected: bool = False
    final_url: str = Field(default="", max_length=1000)
    confirmation_evidence: str = Field(default="", max_length=1000)
    post_submit_screenshot_path: str = Field(default="", max_length=500)
    screenshot_path: str = Field(default="", max_length=500)
    started_at: str = Field(default="", max_length=40)
    completed_at: str = Field(default="", max_length=40)
    #: Requests the page attempted after the hand-off, every one refused by the network guard
    #: (method, host and path only; never the query string).
    requests_after_handoff: list[str] = Field(default_factory=list, max_length=20)


class AttemptResolveRequest(BaseModel):
    """The owner's record of what happened after the form was handed over."""

    model_config = ConfigDict(extra="forbid")

    outcome: Literal["submitted", "not_submitted"]
    note: str = Field(default="", max_length=500)


class JobDecisionRequest(BaseModel):
    """Set a job aside in the decision queue (it changes no gate and no eligibility)."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["dismiss", "snooze", "clear"]
    note: str = Field(default="", max_length=500)
    days: int = Field(default=7, ge=1, le=90)
