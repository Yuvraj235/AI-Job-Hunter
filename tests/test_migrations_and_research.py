import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from job_hunter.agents import company_research
from job_hunter.config import get_settings
from job_hunter.schemas import AgentTaskMessage
from tests.test_company_research import FakeClient, FakeResponse

ROOT = Path(__file__).resolve().parents[1]


def _alembic(tmp_path: Path, monkeypatch) -> tuple[Config, Path]:
    db = tmp_path / "migration.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db}")
    get_settings.cache_clear()
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return config, db


def test_phase2_migration_maps_legacy_data_and_is_reversible(tmp_path, monkeypatch):
    config, db = _alembic(tmp_path, monkeypatch)
    try:
        command.upgrade(config, "20261202_02")
        with sqlite3.connect(db) as con:
            for index, status in enumerate(
                ["CONFIRMED_REMOTE_INDIA", "REJECTED_RELOCATION", "UNKNOWN_REQUIRES_INVESTIGATION"]
            ):
                con.execute(
                    "INSERT INTO jobs (fingerprint, source, source_job_id, title, company, location, country, "
                    "remote_type, job_type, language, description, source_url, application_url, company_url, "
                    "industry, company_stage, eligibility_status, eligibility_reason, eligibility_evidence, "
                    "quality_status, score, score_breakdown, match_details, rejection_reason, status, metadata, "
                    "created_at, updated_at) VALUES (?, 's', '', 'T', 'C', '', '', 'remote', '', '', '', 'u', '', "
                    "'', '', 'unknown', ?, '', '[]', 'pass', 50, '{}', '{}', '', 'needs_review', '{}', "
                    "'2026-12-01', '2026-12-01')",
                    (f"f{index}", status),
                )
        command.upgrade(config, "head")
        with sqlite3.connect(db) as con:
            rows = dict(con.execute("SELECT eligibility_status, pipeline_status FROM jobs").fetchall())
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert rows == {
            "ELIGIBLE_CONFIRMED": "ELIGIBLE",
            "INELIGIBLE": "REJECTED",
            "UNKNOWN_REQUIRES_REVIEW": "ELIGIBILITY_PENDING",
        }
        assert {"status_transitions", "approvals", "source_runs", "ats_boards", "tailored_cvs", "contact_forms"} <= tables
        command.downgrade(config, "20261202_02")
        with sqlite3.connect(db) as con:
            statuses = sorted(row[0] for row in con.execute("SELECT eligibility_status FROM jobs"))
            count = con.execute("SELECT count(*) FROM jobs").fetchone()[0]
        assert count == 3  # no data lost
        assert statuses == ["CONFIRMED_REMOTE_INDIA", "REJECTED_COUNTRY_RESTRICTION", "UNKNOWN_REQUIRES_INVESTIGATION"]
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_company_research_v3_contacts_forms_ats_and_speculative(monkeypatch):
    homepage = """<html><head><title>Example AI</title>
      <meta name="description" content="Example AI builds LLM agents for clinical documentation."></head>
      <body><a href="/careers">Careers</a><a href="/contact">Contact</a>
      <p>Our platform uses PyTorch and LangChain to automate clinical notes with machine learning.</p>
      <p>We are a remote-first, distributed team.</p>
      <p>Our remote employees are based in India.</p>
      <script type="application/ld+json">{"@type":"Organization","founder":[{"@type":"Person","name":"Ada Founder"}],
        "address":{"addressLocality":"London","addressCountry":"UK"}}</script>
      <script type="application/ld+json">{"@type":"Person","name":"Pat Recruiter","jobTitle":"Talent Partner",
        "email":"pat@example.com"}</script>
      </body></html>"""
    careers = """<html><head><title>Careers</title></head><body>
      <p>Don't see a role that fits? Send us your CV at jobs@example.com and tell us about your work.</p>
      <p>We hire candidates in India as remote contractors.</p>
      <a href="https://jobs.ashbyhq.com/exampleai">Open roles</a>
      <a href="mailto:privacy@example.com">Privacy</a>
      <form><input name="name" required><input name="email" type="email" required>
      <input type="file" name="resume"><textarea name="cover_letter"></textarea></form>
      </body></html>"""
    contact = """<html><head><title>Contact</title></head><body>
      <form><input name="company"><input name="email"><label>Request a demo</label></form></body></html>"""
    FakeClient.pages = {
        "https://example.com/robots.txt": ("User-agent: *\nAllow: /", "text/plain"),
        "https://example.com/": (homepage, "text/html"),
        "https://example.com/careers": (careers, "text/html"),
        "https://example.com/contact": (contact, "text/html"),
    }
    FakeClient.request_log = []
    monkeypatch.setattr(company_research.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(
        company_research,
        "_safe_official_url",
        lambda value: (value if value.endswith("/") or "/" in value[8:] else value + "/", "https://example.com/", "example.com")
        if "example.com" in value else None,
    )
    outcome = await company_research.CompanyWebsiteIntelligenceAgent().execute(
        AgentTaskMessage(target_agent="CompanyWebsiteIntelligenceAgent", task_type="t",
                         payload={"job": {"company": "Example AI", "company_url": "https://example.com/"}})
    )
    data = outcome.data
    assert data["research_version"] == company_research.COMPANY_RESEARCH_VERSION and data["researched_at"]
    emails = {item["email"]: item for item in data["contacts"]}
    assert emails["jobs@example.com"]["channel_type"] == "official_recruitment_email"
    assert emails["jobs@example.com"]["rank"] == 1
    assert emails["pat@example.com"]["channel_type"] == "talent_acquisition"
    assert "privacy@example.com" not in emails
    assert data["contacts"][0]["rank"] == 1
    assert data["speculative_status"] == "invited"
    assert {"provider": "ashby", "slug": "exampleai"} == {k: data["ats_boards"][0][k] for k in ("provider", "slug")}
    purposes = {form["url"]: form["purpose"] for form in data["contact_forms"]}
    assert purposes["https://example.com/careers"] == "recruitment"
    assert purposes["https://example.com/contact"] == "sales"
    assert data["headquarters"] == "London, UK"
    assert any(person["name"] == "Ada Founder" for person in data["people"])
    assert data["india_hiring"] == "evidence_found"
    assert any(
        item["source"] == "employer_careers_page"
        and "hire candidates in India" in item["claim"]
        for item in outcome.evidence
    )
    assert not any(
        item["source"] == "employer_careers_page"
        and "remote employees are based in India" in item["claim"]
        for item in outcome.evidence
    )
    assert "PyTorch" in data["tech_stack_mentions"]
    assert data["remote_policy"] != "unknown"
    assert any(item["source"] == "company_website_ai_ml" for item in outcome.evidence)


@pytest.mark.asyncio
async def test_company_research_follows_only_same_site_redirects(monkeypatch):
    class RedirectResponse(FakeResponse):
        def __init__(self, url, location):
            super().__init__(url, "", "text/html")
            self.status_code = 301
            self.headers = {"location": location, "content-type": "text/html"}

    class RedirectClient(FakeClient):
        def stream(self, method, url):
            self.request_log.append((method, url))
            if url == "https://example.com/":
                return RedirectResponse(url, "https://www.example.com/")
            if url == "https://other.com/":
                return RedirectResponse(url, "https://evil.net/")
            body, content_type = self.pages[url]
            return FakeResponse(url, body, content_type)

    RedirectClient.pages = {
        "https://example.com/robots.txt": ("", "text/plain"),
        "https://www.example.com/robots.txt": ("User-agent: *\nAllow: /", "text/plain"),
        "https://www.example.com/": ("<html><head><title>Example</title></head><body>AI</body></html>", "text/html"),
        "https://other.com/robots.txt": ("", "text/plain"),
    }
    RedirectClient.request_log = []
    monkeypatch.setattr(company_research.httpx, "AsyncClient", RedirectClient)

    def safe(value):
        from urllib.parse import urlparse

        host = urlparse(value).hostname or ""
        if host not in {"example.com", "www.example.com", "other.com", "evil.net"}:
            return None
        return value, f"https://{host}/", host

    monkeypatch.setattr(company_research, "_safe_official_url", safe)
    ok = await company_research.CompanyWebsiteIntelligenceAgent().execute(
        AgentTaskMessage(target_agent="CompanyWebsiteIntelligenceAgent", task_type="t",
                         payload={"job": {"company": "Example", "company_url": "https://example.com/"}})
    )
    assert ok.data["status"] == "researched"
    assert ok.data["official_url"] == "https://www.example.com/"
    blocked = await company_research.CompanyWebsiteIntelligenceAgent().execute(
        AgentTaskMessage(target_agent="CompanyWebsiteIntelligenceAgent", task_type="t",
                         payload={"job": {"company": "Other", "company_url": "https://other.com/"}})
    )
    assert blocked.data["status"] == "redirect_off_site"
    assert ("GET", "https://evil.net/") not in RedirectClient.request_log


def test_english_only_quality_checks(monkeypatch):
    import asyncio

    from job_hunter.agents.quality import QualityAssuranceAgent

    german = asyncio.run(
        QualityAssuranceAgent().execute(
            AgentTaskMessage(target_agent="QualityAssuranceAgent", task_type="t", payload={"job": {
                "title": "ML Engineer", "company": "X", "source": "s", "source_url": "https://x/1",
                "language": "de", "description": "Wir suchen eine Person."}})
        )
    )
    assert german.data["quality_status"] == "reject"
    requires_german = asyncio.run(
        QualityAssuranceAgent().execute(
            AgentTaskMessage(target_agent="QualityAssuranceAgent", task_type="t", payload={"job": {
                "title": "ML Engineer", "company": "X", "source": "s", "source_url": "https://x/1",
                "language": "en", "description": "Fluent German is required for this role."}})
        )
    )
    assert requires_german.data["quality_status"] != "pass"
