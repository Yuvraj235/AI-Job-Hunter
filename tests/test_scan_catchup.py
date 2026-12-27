"""The launchd missed-scan catch-up script (scripts/launchd/scan-catchup.sh).

The script runs against a fake Job Hunter API on 127.0.0.1; the clock and the notification
command are replaced through its test hooks, so no real notification is shown and nothing
leaves the machine.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "launchd" / "scan-catchup.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("curl") is None or not Path("/bin/sh").exists(), reason="needs /bin/sh and curl"
)

MONDAY = "2026-12-07"
TUESDAY = "2026-12-08"


class FakeApi:
    """A stand-in for the Job Hunter API that records every request."""

    def __init__(self) -> None:
        self.health_code = 200
        self.scan_code = 200
        self.scan_body: dict = {"skipped": False, "result": {}}
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, code: int, body: dict) -> None:
                payload = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802
                api.requests.append(("GET", self.path, dict(self.headers)))
                if self.path == "/api/v1/health":
                    self._reply(api.health_code, {"status": "ok"})
                else:
                    self._reply(404, {})

            def do_POST(self) -> None:  # noqa: N802
                api.requests.append(("POST", self.path, dict(self.headers)))
                if self.path.startswith("/api/v1/scan/scheduled"):
                    self._reply(api.scan_code, api.scan_body)
                else:
                    self._reply(404, {})

            def log_message(self, *args) -> None:  # keep test output quiet
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def scans(self) -> list[tuple[str, str, dict[str, str]]]:
        return [request for request in self.requests if request[0] == "POST"]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def api():
    server = FakeApi()
    yield server
    server.close()


@pytest.fixture
def run(tmp_path):
    state_dir = tmp_path / "support"
    alerts = tmp_path / "alerts.txt"
    notifier = tmp_path / "notify.sh"
    notifier.write_text(f'#!/bin/sh\nprintf "%s\\n" "$1" >> "{alerts}"\n')
    notifier.chmod(0o700)

    def _run(api_url: str, now: str, header_file: str = "") -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(tmp_path),
            "CATCHUP_NOW": now,
            "CATCHUP_NOTIFY_CMD": str(notifier),
            "CATCHUP_SCAN_TIMEOUT": "10",
        }
        result = subprocess.run(
            ["/bin/sh", str(SCRIPT), api_url, header_file, str(state_dir)],
            env=env, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stderr
        return result

    _run.state_dir = state_dir  # type: ignore[attr-defined]
    _run.alerts = lambda: alerts.read_text().splitlines() if alerts.exists() else []  # type: ignore[attr-defined]
    _run.state = lambda: (state_dir / "catchup.state").read_text().split()  # type: ignore[attr-defined]
    return _run


def _closed_port_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"


@pytest.mark.parametrize(
    "now",
    [
        "2026-12-12 10:00 6",  # Saturday
        "2026-12-13 10:00 7",  # Sunday
        f"{TUESDAY} 08:14 2",  # before n8n's 08:00 run has had its chance
        f"{TUESDAY} 23:00 2",  # too late in the day
        f"{TUESDAY} 03:00 2",
    ],
)
def test_does_nothing_on_weekends_or_outside_the_daytime_window(api, run, now):
    run(api.url, now)
    assert api.requests == []
    assert run.alerts() == []
    assert not run.state_dir.exists()


def test_scan_already_done_today_is_silent_and_stops_retrying(api, run):
    api.scan_body = {"skipped": True, "reason": "A scan completed at 08:01."}
    run(api.url, f"{TUESDAY} 08:30 2")
    assert [request[0] for request in api.requests] == ["GET", "POST"]
    assert run.alerts() == []
    assert run.state()[:2] == [TUESDAY, "done"]
    run(api.url, f"{TUESDAY} 09:00 2")  # the 30-minute retry: nothing left to do
    assert len(api.requests) == 2


def test_missed_scan_catches_up_once_and_tells_the_owner(api, run):
    run(api.url, f"{TUESDAY} 10:30 2")
    assert len(api.scans) == 1
    assert run.alerts() == [
        "Today's 08:00 job scan had not run (the Mac was probably asleep), so it ran at 10:30."
    ]
    run(api.url, f"{TUESDAY} 11:00 2")
    assert len(api.scans) == 1 and len(run.alerts()) == 1


@pytest.mark.parametrize(
    ("clock", "hours"),
    [("08:15", "1.25"), ("08:30", "1.50"), ("09:08", "2.13"), ("14:45", "7.75"), ("22:59", "15.98")],
)
def test_counts_any_scan_since_07_00_as_todays(api, run, clock, hours):
    # A leading zero ("08", "09") must not be read as an octal number.
    run(api.url, f"{TUESDAY} {clock} 2")
    assert api.scans[0][1] == f"/api/v1/scan/scheduled?min_interval_hours={hours}"


def test_app_down_waits_silently_until_noon_then_alerts_once(api, run):
    api.health_code = 503
    run(api.url, f"{TUESDAY} 08:30 2")
    run(api.url, f"{TUESDAY} 11:30 2")
    assert api.scans == [] and run.alerts() == []
    run(api.url, f"{TUESDAY} 12:00 2")
    run(api.url, f"{TUESDAY} 12:30 2")
    assert run.alerts() == [
        "Today's job scan has not run: the Job Hunter app is not responding. Open OrbStack (Docker) and check it."
    ]
    assert run.state()[1] == "pending"  # it keeps trying
    api.health_code = 200
    run(api.url, f"{TUESDAY} 13:00 2")
    assert len(api.scans) == 1 and run.state()[1] == "done"


def test_unreachable_app_is_a_quick_retry_not_a_hang(run):
    # A dark wake: Docker is frozen or not running, so nothing answers.
    result = run(_closed_port_url(), f"{TUESDAY} 08:30 2")
    assert "not responding" in result.stdout
    assert run.state()[1] == "pending" and run.alerts() == []


def test_repeated_scan_failures_alert_once_after_three(api, run):
    api.scan_code = 502
    api.scan_body = {"detail": "Discovery run failed: ConnectError."}
    for clock in ("08:30", "09:00"):
        run(api.url, f"{TUESDAY} {clock} 2")
    assert run.alerts() == []
    run(api.url, f"{TUESDAY} 09:30 2")
    run(api.url, f"{TUESDAY} 10:00 2")
    assert run.alerts() == ["Today's job scan failed 3 times. Open the dashboard (Agents and Source health tabs)."]
    assert run.state()[1:3] == ["pending", "4"]
    api.scan_code = 200
    api.scan_body = {"skipped": False, "result": {}}
    run(api.url, f"{TUESDAY} 10:30 2")
    assert run.state()[1] == "done" and len(run.alerts()) == 2


@pytest.mark.parametrize(
    ("code", "alert"),
    [
        (401, "No job scan today: the scheduler's API token was refused. Create a new one (docs/SCHEDULER.md)."),
        (403, "No job scan today: the scheduler's API token was refused. Create a new one (docs/SCHEDULER.md)."),
        (423, "No job scan today: the emergency stop is on."),
    ],
)
def test_refused_token_or_emergency_stop_stops_for_the_day(api, run, code, alert):
    api.scan_code = code
    run(api.url, f"{TUESDAY} 08:30 2")
    assert run.alerts() == [alert] and run.state()[1] == "stopped"
    run(api.url, f"{TUESDAY} 09:00 2")
    assert len(api.scans) == 1 and len(run.alerts()) == 1  # no retry, no repeat alert


def test_alert_text_never_includes_what_the_server_sent(api, run):
    api.scan_body = {"skipped": False, "result": {"note": "<script>do something</script>"}}
    run(api.url, f"{TUESDAY} 10:30 2")
    assert all("script" not in alert for alert in run.alerts())
    assert not (run.state_dir / "scan-response.json").exists()


def test_token_comes_from_the_header_file_and_never_appears_in_the_log(api, run, tmp_path):
    header = tmp_path / "scheduler-auth.header"
    header.write_text("Authorization: Bearer jht_service-token\n")
    header.chmod(0o600)
    result = run(api.url, f"{TUESDAY} 10:30 2", header_file=str(header))
    assert [request[2].get("Authorization") for request in api.scans] == ["Bearer jht_service-token"]
    assert "jht_" not in result.stdout + result.stderr
    assert "jht_" not in (run.state_dir / "catchup.state").read_text()


def test_without_a_header_file_no_authorization_is_sent(api, run):
    run(api.url, f"{TUESDAY} 10:30 2")
    assert "Authorization" not in api.scans[0][2]


def test_missing_header_file_stops_and_tells_the_owner(api, run, tmp_path):
    run(api.url, f"{TUESDAY} 08:30 2", header_file=str(tmp_path / "gone.header"))
    assert api.requests == []
    assert run.state()[1] == "stopped"
    assert run.alerts() == [
        "No job scan today: the scheduler's API credential file is missing. Reinstall it (docs/SCHEDULER.md)."
    ]


def test_yesterdays_or_damaged_state_starts_a_fresh_day(api, run):
    run.state_dir.mkdir(mode=0o700)
    state = run.state_dir / "catchup.state"
    state.write_text(f"{MONDAY} stopped 3 1 1\n")
    run(api.url, f"{TUESDAY} 08:30 2")
    assert len(api.scans) == 1 and run.state()[:2] == [TUESDAY, "done"]
    state.write_text(f"{TUESDAY} bogus x;rm\n")
    run(api.url, f"{TUESDAY} 09:00 2")
    assert len(api.scans) == 2 and run.state() == [TUESDAY, "done", "0", "0", "0"]


def test_state_is_private_to_the_owner(api, run):
    run(api.url, f"{TUESDAY} 08:30 2")
    assert run.state_dir.stat().st_mode & 0o777 == 0o700
    assert (run.state_dir / "catchup.state").stat().st_mode & 0o077 == 0
    assert os.access(SCRIPT, os.R_OK)
