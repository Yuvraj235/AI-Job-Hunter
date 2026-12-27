"""Typed input/output contracts for the runtime agents.

The orchestrator validates every agent's input payload before execution and its
output data afterwards. A contract violation is recorded as a failed task instead of
silently propagating malformed data.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Loose(BaseModel):
    model_config = ConfigDict(extra="allow")


# ----------------------------------------------------------------- inputs
class JobInputPayload(_Loose):
    job: dict[str, Any]
    profile: dict[str, Any] = Field(default_factory=dict)


class DiscoveryInput(_Loose):
    sources: list[str]
    limit_per_source: int = 100
    discovered_boards: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)


class EligibilityInput(JobInputPayload):
    company_research: dict[str, Any] = Field(default_factory=dict)


class ApplicationInput(JobInputPayload):
    controls: dict[str, Any] = Field(default_factory=dict)
    tailoring: dict[str, Any] = Field(default_factory=dict)
    company_research: dict[str, Any] = Field(default_factory=dict)


class OutreachInput(JobInputPayload):
    company_research: dict[str, Any] = Field(default_factory=dict)
    contacts: list[dict[str, Any]] = Field(default_factory=list)
    mode: Literal["vacancy", "speculative"] = "vacancy"


class FollowUpInput(_Loose):
    job: dict[str, Any] = Field(default_factory=dict)
    profile: dict[str, Any] = Field(default_factory=dict)
    application: dict[str, Any] = Field(default_factory=dict)


class ReportInput(_Loose):
    stats: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------- outputs
class DiscoveryOutput(_Loose):
    jobs: list[dict[str, Any]]
    source_health: dict[str, dict[str, Any]]


class StartupOutput(_Loose):
    company_size: int | None = None
    company_stage: str = "unknown"
    is_startup: bool | None = None


class ResearchOutput(_Loose):
    status: str
    contacts: list[dict[str, Any]] = Field(default_factory=list)


class EligibilityOutput(_Loose):
    status: str
    reason: str
    evidence: list[dict[str, Any]]
    confidence: float = 0.0
    details: dict[str, Any] = Field(default_factory=dict)


class MatchOutput(_Loose):
    score: int = Field(ge=0, le=100)
    score_breakdown: dict[str, Any]
    match_details: dict[str, Any]


class QualityOutput(_Loose):
    quality_status: Literal["pass", "manual_review", "reject"]
    issues: list[str] = Field(default_factory=list)


class TailoringOutput(_Loose):
    variant_created: bool
    selected_verified_bullets: list[str] = Field(default_factory=list)


class ApplicationOutput(_Loose):
    application_status: str
    ready: bool
    submission_attempted: Literal[False] = False
    blocked_reasons: list[str] = Field(default_factory=list)


class ReviewOutput(_Loose):
    verdict: Literal["pass", "pass_with_notes", "hold"]
    issues: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class OutreachOutput(_Loose):
    draft_created: bool
    status: str


class FollowUpOutput(_Loose):
    follow_up_created: bool
    status: str


class ReportOutput(_Loose):
    metrics: dict[str, Any] = Field(default_factory=dict)


CONTRACTS: dict[str, tuple[type[BaseModel], type[BaseModel]]] = {
    "GlobalJobResearcher": (DiscoveryInput, DiscoveryOutput),
    "StartupHunterAgent": (JobInputPayload, StartupOutput),
    "CompanyWebsiteIntelligenceAgent": (JobInputPayload, ResearchOutput),
    "IndiaEligibilityAgent": (EligibilityInput, EligibilityOutput),
    "CVMatchingAgent": (JobInputPayload, MatchOutput),
    "QualityAssuranceAgent": (JobInputPayload, QualityOutput),
    "ResumeTailoringAgent": (JobInputPayload, TailoringOutput),
    "ApplicationAgent": (ApplicationInput, ApplicationOutput),
    "ApplicationReviewAgent": (JobInputPayload, ReviewOutput),
    "RecruiterOutreachAgent": (OutreachInput, OutreachOutput),
    "FollowUpAgent": (FollowUpInput, FollowUpOutput),
    "ReportingAgent": (ReportInput, ReportOutput),
}
