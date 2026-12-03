from urllib.parse import urlparse, urlunparse

import httpx
import pytest

from job_hunter.agents import company_research
from job_hunter.schemas import AgentTaskMessage


class FakeResponse:
    def __init__(self, url: str, body: str, content_type: str):
        self.url = httpx.URL(url)
        self.body = body.encode()
        self.status_code = 200
        self.headers = {
            "content-length": str(len(self.body)),
            "content-type": content_type,
        }
        self.encoding = "utf-8"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def aiter_bytes(self):
        yield self.body


class FakeClient:
    pages = {}
    request_log = []

    def __init__(self, **_kwargs):
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def stream(self, method: str, url: str):
        self.request_log.append((method, url))
        body, content_type = self.pages[url]
        return FakeResponse(url, body, content_type)


def test_eligibility_evidence_is_labelled_by_the_page_actually_fetched():
    # P0 audit item 4: the old rule treated every page fetched during an eligibility follow-up
    # as a careers page. The page type now comes from the fetched page itself.
    assert not company_research._is_careers_evidence_page("https://example.com/")
    assert not company_research._is_careers_evidence_page("https://example.com/about")
    assert not company_research._is_careers_evidence_page("https://example.com/products/agents")
    assert company_research._is_careers_evidence_page("https://example.com/careers")
    assert company_research._is_careers_evidence_page("https://example.com/company/jobs")


@pytest.mark.asyncio
async def test_company_agent_researches_bounded_same_origin_pages(monkeypatch):
    homepage = """<html><head><title>Example AI</title>
      <meta name="description" content="Example AI builds clinical software."></head>
      <body><h1>Example AI</h1>
      <a href="/careers">Careers</a><a href="/about">About us</a>
      <a href="/product">Products</a><a href="http://127.0.0.1/private">Careers</a>
      <p>We raised our Series A to build RAG products.</p>
      <p>Our engineering team builds AI systems for clinical NLP.</p>
      <script type="application/ld+json">{"@type":"Organization","numberOfEmployees":25}</script>
      </body></html>"""
    careers = """<html><head><title>Careers | Example AI</title></head><body>
      <p>Candidates in India may work remotely with our team.</p>
      <a href="mailto:careers@example.ai">Careers email</a>
      <script type="application/ld+json">{"@type":"JobPosting","title":"ML Engineer","url":"https://example.com/careers/ml-engineer"}</script>
      </body></html>"""
    about = "<html><head><title>About Example AI</title></head><body>We build clinical NLP tools.</body></html>"
    product = """<html><head><title>Products</title>
      <meta name="description" content="Clinical NLP platform." /></head></html>"""
    FakeClient.pages = {
        "https://example.com/robots.txt": ("User-agent: *\nAllow: /", "text/plain"),
        "https://example.com/": (homepage, "text/html"),
        "https://example.com/careers": (careers, "text/html"),
        "https://example.com/about": (about, "text/html"),
        "https://example.com/product": (product, "text/html"),
    }
    FakeClient.request_log = []
    monkeypatch.setattr(company_research.httpx, "AsyncClient", FakeClient)

    def safe_url(value: str):
        parsed = urlparse(value)
        if parsed.hostname != "example.com":
            return None
        target = urlunparse(
            (parsed.scheme, parsed.netloc, parsed.path or "/", "", parsed.query, "")
        )
        return target, f"{parsed.scheme}://{parsed.hostname}/", parsed.hostname

    monkeypatch.setattr(company_research, "_safe_official_url", safe_url)
    message = AgentTaskMessage(
        target_agent="CompanyWebsiteIntelligenceAgent",
        task_type="official_company_homepage_research",
        payload={
            "job": {
                "company": "Example AI",
                "company_url": "https://example.com",
                "source_url": "https://jobs.example.ai/ml-engineer",
            }
        },
    )

    outcome = await company_research.CompanyWebsiteIntelligenceAgent().execute(message)

    assert outcome.data["status"] == "researched"
    assert outcome.data["research_version"] == company_research.COMPANY_RESEARCH_VERSION
    assert outcome.data["pages_researched"] == [
        "https://example.com/",
        "https://example.com/careers",
        "https://example.com/about",
        "https://example.com/product",
    ]
    assert outcome.data["company_size"] == 25
    assert outcome.data["company_stage"] == "Series A"
    assert outcome.data["is_startup"] is True
    assert outcome.data["careers_url"] == "https://example.com/careers"
    assert outcome.data["contacts"][0]["email"] == "careers@example.ai"
    assert outcome.data["open_positions"][0]["title"] == "ML Engineer"
    assert any("India" in claim for claim in outcome.data["india_eligibility_evidence"])
    assert any("RAG" in claim for claim in outcome.data["technology_evidence"])
    assert len(FakeClient.request_log) <= 5
    assert all("127.0.0.1" not in url for _, url in FakeClient.request_log)


def test_research_links_are_same_origin_and_prioritized():
    soup = company_research.BeautifulSoup(
        '<a href="/product">Product</a><a href="https://other.example/about">About</a>'
        '<a href="/careers">Careers</a><a href="/about">About</a>'
        '<a href="/guides/changing-careers-interview">How to interview after changing careers</a>',
        "html.parser",
    )

    links = company_research._internal_research_links(soup, "https://example.com/", "example.com")

    assert links == [
        "https://example.com/careers",
        "https://example.com/about",
        "https://example.com/product",
    ]


def test_company_facts_avoid_misclassifying_career_guides_and_role_team_size():
    html = """<html><body>
      <a href="/guides/changing-careers-interview">How to interview after changing careers</a>
      <a href="/careers">Careers</a>
      <p>Lead a team of 3 engineers on the product.</p>
      <p>135 team members build the platform.</p>
    </body></html>"""

    facts = company_research._company_page_facts(html, "https://example.com/", "example.com")

    assert [item["url"] for item in facts["careers_links"]] == ["https://example.com/careers"]
    assert facts["company_size_evidence"] == ["135 team members build the platform."]
