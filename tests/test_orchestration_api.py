"""The new orchestration routes over HTTP, with real authentication (temporary database, no network).

Verifier, shadow mode, read-only inbox, supervisor and digest: what a service token (n8n) may
call, what stays the owner's, and that none of them sends anything.
"""

from __future__ import annotations

import json

import httpx

from job_hunter.verification import verifier as verifier_module
from job_hunter.verification.fetch import VerifierFetcher
from tests.test_phase_b_api import _owner, _service, world  # noqa: F401 - pytest fixture

GH_API = "https://boards-api.greenhouse.io/v1/boards/exampleai/jobs/4012345"
POSTING = {"id": 4012345, "title": "LLM Engineer", "location": {"name": "Remote, India"},
           "content": "We are hiring an LLM Engineer. This is a remote role open to candidates in India."}


def _scan(world) -> None:  # noqa: F811
    """Discovery, then the owner confirms the employer and re-checks: a real packet exists."""
    owner = _owner(world)
    response = world.client.post("/api/v1/scan", json={"sources": ["jobicy"]}, headers=owner)
    assert response.status_code == 200, response.text
    queue = world.client.get("/api/v1/decisions", headers=owner).json()
    job_id = queue["sections"]["identity"][0]["jobs"][0]["job_id"]
    confirmed = world.client.post("/api/v1/employers/identity/confirm", headers=owner, json={
        "company": "Example AI", "url": "https://example.ai", "confirmed": True, "note": "test"})
    assert confirmed.status_code == 200, confirmed.text
    assert world.client.post(f"/api/v1/jobs/{job_id}/recheck", headers=owner).status_code == 200


def _mock_fetch(monkeypatch) -> list[str]:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url}")
        if str(request.url) == GH_API:
            return httpx.Response(200, content=json.dumps(POSTING).encode())
        return httpx.Response(404, content=b"{}")

    monkeypatch.setattr(verifier_module, "VerifierFetcher",
                        lambda: VerifierFetcher(transport=httpx.MockTransport(handler)))
    return seen


def test_n8n_runs_shadow_mode_supervisor_and_digest_but_not_owner_actions(world, monkeypatch):  # noqa: F811
    _scan(world)
    seen = _mock_fetch(monkeypatch)
    pipeline = _service(world, ["pipeline", "read"], "n8n")

    run = world.client.post("/api/v1/verification/shadow-run", json={"limit": 5}, headers=pipeline)
    assert run.status_code == 200, run.text
    body = run.json()
    assert body["mode"] == "shadow" and body["verified"] >= 1 and "nothing was sent" in body["note"]
    assert seen and all(item.startswith("GET ") for item in seen)  # the verifier only reads

    report = world.client.get("/api/v1/verification/shadow-report", headers=pipeline).json()
    assert report["evaluated"] == body["verified"] and report["shadow_exit_ready"] is False

    application_id = body["results"][0]["application_id"]
    # A live verification and a shadow review are the owner's.
    assert world.client.post(f"/api/v1/applications/{application_id}/verify", json={"mode": "live"},
                             headers=pipeline).status_code == 403
    assert world.client.post("/api/v1/verification/shadow-review", headers=pipeline, json={
        "verification_id": 1, "agrees_with_verdict": True}).status_code == 403

    inbox = world.client.post("/api/v1/inbox/sync", headers=pipeline)
    assert inbox.status_code == 200 and inbox.json()["connected"] is False

    health = world.client.get("/api/v1/health/agents", headers=pipeline)
    assert health.status_code == 200 and "agents" in health.json() and "breakers" in health.json()
    supervisor = world.client.post("/api/v1/supervisor/run", headers=pipeline).json()
    assert supervisor["tripped"] == [] and supervisor["emergency_stop_turned_on"] is False
    digest = world.client.post("/api/v1/digest/daily", headers=pipeline)
    assert digest.status_code == 200 and digest.json()["saved_to"].startswith("digest-")


def test_the_owner_verifies_one_packet_and_reviews_the_decision(world, monkeypatch):  # noqa: F811
    _scan(world)
    _mock_fetch(monkeypatch)
    owner = _owner(world)
    run = world.client.post("/api/v1/verification/shadow-run", json={"limit": 5},
                            headers=_service(world, ["pipeline"], "n8n")).json()
    application_id = run["results"][0]["application_id"]

    record = world.client.post(f"/api/v1/applications/{application_id}/verify", json={"mode": "shadow"},
                               headers=owner)
    assert record.status_code == 200, record.text
    assert record.json()["mode"] == "shadow" and set(record.json()["checks"]) >= {
        "official_vacancy", "india_eligibility", "vacancy_status", "destination", "duplicates", "candidate_facts"}
    history = world.client.get(f"/api/v1/applications/{application_id}/verifications", headers=owner).json()
    assert len(history) == 2

    review = world.client.post("/api/v1/verification/shadow-review", headers=owner, json={
        "verification_id": record.json()["id"], "agrees_with_verdict": True})
    assert review.status_code == 200 and review.json()["recorded"] is True
    assert world.client.post("/api/v1/verification/shadow-review", headers=owner, json={
        "verification_id": 99999, "agrees_with_verdict": True}).status_code == 404
