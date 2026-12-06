"""Suite-wide safety net: no test fetches employer application questions over the network.

Packet preparation asks the ATS adapter for the posting's application questions
(``job_hunter.orchestrator.fetch_application_questions``). Tests get "unavailable" unless they
patch it themselves with local fixtures.
"""

from __future__ import annotations

import pytest

from job_hunter import orchestrator
from job_hunter.ats_adapters import QuestionFetch


@pytest.fixture(autouse=True)
def _no_network_application_questions(monkeypatch):
    async def unavailable(url: str) -> QuestionFetch:
        return QuestionFetch(status="unavailable", detail="Network disabled in tests.")

    monkeypatch.setattr(orchestrator, "fetch_application_questions", unavailable)
