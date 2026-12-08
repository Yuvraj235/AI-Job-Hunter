from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "local"
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    database_url: str = f"sqlite:///{PROJECT_ROOT / 'data/private/job_hunter.sqlite3'}"
    private_data_dir: Path = PROJECT_ROOT / "data/private"
    timezone: str = "Asia/Kolkata"

    # Outbound safety controls. Every one of these is OFF by default and is enforced
    # centrally by job_hunter.permissions.PermissionGuard.
    dry_run: bool = True
    auto_submit_enabled: bool = False
    # Owner-assisted submission (Phase B): the form assistant reserves a durable attempt, fills an
    # offline reference copy of the approved packet (its browser cannot send anything) and hands
    # the attempt to the owner, who submits in their own browser. The system never submits.
    # Separate from AUTO_SUBMIT_ENABLED; OFF by default.
    assisted_submit_enabled: bool = False
    email_send_enabled: bool = False
    contact_form_submit_enabled: bool = False
    follow_up_send_enabled: bool = False
    emergency_stop: bool = False
    # Candidate policy: the candidate stays in India. Relocation roles are never queued.
    relocation_enabled: bool = False
    english_only: bool = True
    # When true (default), every external action also needs a per-item human approval
    # recorded in the dashboard, even after its *_ENABLED switch is turned on.
    outbound_approval_required: bool = True

    applications_per_day: int = Field(default=20, ge=1, le=100)
    max_applications_per_day: int = Field(default=100, ge=1, le=100)
    daily_job_target: int = Field(default=100, ge=1, le=100)
    company_research_budget: int = Field(default=100, ge=0, le=1000)
    official_lookup_budget: int = Field(default=40, ge=0, le=500)
    official_lookup_retry_days: int = Field(default=3, ge=0, le=60)
    company_research_concurrency: int = Field(default=5, ge=1, le=10)
    company_research_timeout_seconds: float = Field(default=45.0, ge=5, le=300)
    source_max_concurrency: int = Field(default=5, ge=1, le=20)
    source_retry_attempts: int = Field(default=3, ge=1, le=5)
    source_boards_json: str = ""
    # Sources that are added to every scheduled scan request so an older n8n workflow
    # export picks up newly added adapters without being re-imported.
    discovery_default_sources: str = (
        "startupjobs,hackernews,jobicy,remotive,adzuna,arbeitnow,himalayas,remoteok,"
        "weworkremotely,workingnomads,greenhouse,lever,ashby,smartrecruiters,workable,personio"
    )
    # Optional Adzuna API credentials; an unconfigured source is reported as skipped.
    adzuna_app_id: str = ""
    adzuna_app_key: str = ""
    min_application_score: int = Field(default=70, ge=0, le=100)
    min_eligibility_confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    # An "open" vacancy status older than this must be re-verified before a packet is ready.
    vacancy_verification_max_age_hours: int = Field(default=72, ge=1, le=720)
    agent_task_description_chars: int = Field(default=1500, ge=0, le=50_000)
    # Visible copies of tailored CVs for the owner (job_hunter.cv_export), named
    # "<Company> - <Role> - <YYYY-MM-DD>.pdf/.docx". "off" disables them. The private copies
    # under data/private/tailored_cvs are always kept. Inside Docker only a mounted folder is
    # used (docker-compose.yml mounts it at /visible-cvs and sets this to that path).
    tailored_cv_export_dir: str = "~/Documents/Job Hunter/Tailored CVs"

    # Follow-up policy.
    follow_up_after_days: int = Field(default=7, ge=2, le=60)
    max_follow_ups: int = Field(default=1, ge=0, le=3)

    # Gmail: drafts by default. Reply tracking needs the extra read-only scope.
    google_oauth_client_id: str = ""
    google_oauth_client_secret: str = ""
    google_oauth_redirect_uri: str = "http://localhost:8000/api/v1/gmail/callback"
    gmail_reply_tracking_enabled: bool = False
    dashboard_url: str = "http://localhost:8501"

    # Optional model provider. "none" keeps every agent deterministic.
    llm_provider: str = "none"
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = ""
    openai_api_key: str = ""
    openai_model: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    llm_timeout_seconds: float = Field(default=60.0, ge=5, le=600)

    # Employer-form assistant (Playwright, host-side).
    form_assist_headless: bool = False

    # API authentication (job_hunter.auth). Loopback binding is NOT authentication: every
    # route except /health, /auth/login and the two Gmail OAuth browser hops needs a bearer
    # credential with the route's scope. Host and Origin are validated (DNS rebinding).
    api_allowed_hosts: str = "localhost,127.0.0.1,::1,api"
    #: Browser origins allowed to call the API with an Origin header (none by default: the
    #: dashboard calls the API from its server, never from browser JavaScript).
    api_allowed_origins: str = ""
    api_session_hours: int = Field(default=12, ge=1, le=72)
    api_session_idle_minutes: int = Field(default=30, ge=5, le=720)
    api_service_token_days: int = Field(default=90, ge=1, le=365)
    api_login_max_failures: int = Field(default=5, ge=3, le=20)

    # Employer identity trust lifetime (job_hunter.employer_identity).
    identity_confirmation_ttl_days: int = Field(default=365, ge=1, le=1095)
    identity_registry_ttl_days: int = Field(default=365, ge=1, le=1095)
    identity_linked_board_ttl_days: int = Field(default=90, ge=1, le=365)

    source_timeout_seconds: float = 20.0

    @field_validator("llm_provider")
    @classmethod
    def _provider(cls, value: str) -> str:
        normalized = (value or "none").strip().casefold()
        if normalized not in {"none", "ollama", "openai"}:
            raise ValueError("LLM_PROVIDER must be none, ollama or openai.")
        return normalized

    @property
    def allowed_hosts(self) -> frozenset[str]:
        return frozenset(
            item.strip().casefold().strip("[]") for item in self.api_allowed_hosts.split(",") if item.strip()
        )

    @property
    def allowed_origins(self) -> frozenset[str]:
        return frozenset(
            item.strip().rstrip("/").casefold() for item in self.api_allowed_origins.split(",") if item.strip()
        )

    @property
    def resume_dir(self) -> Path:
        return self.private_data_dir / "resumes"

    @property
    def tailored_cv_dir(self) -> Path:
        return self.private_data_dir / "tailored_cvs"

    @property
    def evidence_dir(self) -> Path:
        return self.private_data_dir / "evidence"

    @property
    def effective_daily_application_limit(self) -> int:
        return min(self.applications_per_day, self.max_applications_per_day)

    @property
    def default_sources(self) -> list[str]:
        return [item.strip().casefold() for item in self.discovery_default_sources.split(",") if item.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
