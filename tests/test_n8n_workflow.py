import json
from pathlib import Path


def test_daily_discovery_workflow_has_safety_and_reporting_steps():
    workflow_path = Path(__file__).parents[1] / "n8n" / "workflows" / "daily-discovery.json"
    workflow = json.loads(workflow_path.read_text())
    nodes = {node["name"]: node for node in workflow["nodes"]}

    assert workflow["active"] is True
    assert workflow["settings"]["timezone"] == "Asia/Kolkata"
    assert set(nodes) == {
        "Run manually",
        "Weekday at 8 AM IST",
        "Check local API health",
        "Safety preflight",
        "Discover and process jobs",
        "Read pipeline summary",
        "Build run summary",
    }
    assert (
        nodes["Weekday at 8 AM IST"]["parameters"]["rule"]["interval"][0]["expression"]
        == "0 8 * * 1-5"
    )

    connections = workflow["connections"]
    assert connections["Run manually"]["main"][0][0]["node"] == "Check local API health"
    assert connections["Weekday at 8 AM IST"]["main"][0][0]["node"] == "Check local API health"
    assert connections["Check local API health"]["main"][0][0]["node"] == "Safety preflight"
    assert connections["Safety preflight"]["main"][0][0]["node"] == "Discover and process jobs"
    assert connections["Discover and process jobs"]["main"][0][0]["node"] == "Read pipeline summary"
    assert connections["Read pipeline summary"]["main"][0][0]["node"] == "Build run summary"

    gate_code = nodes["Safety preflight"]["parameters"]["jsCode"]
    for required_gate in (
        "candidateProfileImported",
        "dryRunEnabled",
        "emergencyStopOff",
        "applicationSubmissionOff",
        "emailSendingOff",
        "contactFormSubmissionOff",
        "followUpSendingOff",
        "linkedInAutomationOff",
        "indeedAutomationOff",
    ):
        assert required_gate in gate_code

    sources = gate_code.split("sources: [", 1)[1].split("]", 1)[0].casefold()
    assert all(
        source in sources
        for source in (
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
    )
    assert "linkedin" not in sources
    assert "indeed" not in sources
    assert "limit_per_source: 100" in gate_code
    assert "include_default_sources: true" in gate_code


def test_daily_discovery_workflow_authenticates_without_embedding_a_secret():
    workflow_path = Path(__file__).parents[1] / "n8n" / "workflows" / "daily-discovery.json"
    raw = workflow_path.read_text()
    workflow = json.loads(raw)
    http_nodes = [node for node in workflow["nodes"] if node["type"] == "n8n-nodes-base.httpRequest"]
    assert len(http_nodes) == 3
    for node in http_nodes:
        assert node["parameters"]["authentication"] == "genericCredentialType"
        assert node["parameters"]["genericAuthType"] == "httpHeaderAuth"
        assert node["credentials"] == {"httpHeaderAuth": {"id": "jobHunterApiToken", "name": "Job Hunter API token"}}
        assert "headerParameters" not in node["parameters"]
    urls = {node["name"]: node["parameters"]["url"] for node in http_nodes}
    # The safety preflight reads the switches from the authenticated status route (health is liveness only).
    assert urls["Check local API health"] == "http://api:8000/api/v1/system/status"
    for secret_marker in ("jht_", "jhs_", "Bearer ", "Authorization"):
        assert secret_marker not in raw
