from functools import lru_cache
from pathlib import Path

from pydantic import Field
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
    dry_run: bool = True
    auto_submit_enabled: bool = False
    email_send_enabled: bool = False
    contact_form_submit_enabled: bool = False
    follow_up_send_enabled: bool = False
    emergency_stop: bool = False
    applications_per_day: int = Field(default=20, ge=1, le=100)
    max_applications_per_day: int = Field(default=100, ge=1, le=100)
    daily_job_target: int = Field(default=100, ge=1, le=100)
    company_research_budget: int = Field(default=100, ge=0, le=1000)
    source_max_concurrency: int = Field(default=5, ge=1, le=20)
    source_retry_attempts: int = Field(default=3, ge=1, le=5)
    source_boards_json: str = ""
    min_application_score: int = 70
    google_oauth_client_id: str = ""
    google_oauth_client_secret: str = ""
    google_oauth_redirect_uri: str = "http://localhost:8000/api/v1/gmail/callback"
    dashboard_url: str = "http://localhost:8501"
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = ""
    source_timeout_seconds: float = 20.0

    @property
    def resume_dir(self) -> Path:
        return self.private_data_dir / "resumes"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
