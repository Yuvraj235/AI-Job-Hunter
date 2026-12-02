"""Local health check: API, safety controls, scheduler freshness, sources, n8n, dashboard.

Exit code 0 = healthy, 1 = warnings, 2 = the API is unreachable. Read-only.
"""

from __future__ import annotations

import os
import sys

import httpx

API = os.getenv("JOB_HUNTER_API_URL", "http://127.0.0.1:8000").rstrip("/")


def main() -> int:
    problems: list[str] = []
    try:
        health = httpx.get(f"{API}/api/v1/health", timeout=10).json()
        stats = httpx.get(f"{API}/api/v1/stats", timeout=30).json()
    except httpx.HTTPError as exc:
        print(f"API unreachable at {API}: {type(exc).__name__}. Start OrbStack, then scripts/start.sh.")
        return 2
    print(f"API: {health.get('status')}  profile imported: {health.get('profile_imported')}")
    unsafe = [
        key
        for key in ("auto_submit_enabled", "email_send_enabled", "contact_form_submit_enabled", "follow_up_send_enabled")
        if health.get(key)
    ]
    print(f"DRY_RUN={health.get('dry_run')}  enabled outbound switches: {unsafe or 'none'}")
    if health.get("emergency_stop"):
        problems.append("Emergency stop is ON.")
    scheduler = stats.get("scheduler", {})
    print(f"Last scan: {scheduler.get('last_scan_at')}  next: {scheduler.get('next_run')}")
    if scheduler.get("overdue"):
        problems.append("Scheduled discovery looks overdue.")
    for row in stats.get("source_health_history", []):
        if row.get("reliability", 1) < 0.5:
            problems.append(f"Source {row['source']} reliability {row['reliability']}: {row.get('last_error', '')[:120]}")
    failed = stats.get("failed_workflows", {})
    if failed.get("scan_failures_today"):
        problems.append(f"{failed['scan_failures_today']} scan failure(s) today.")
    for name, url in (("n8n", "http://127.0.0.1:5678/healthz"), ("dashboard", "http://127.0.0.1:8501/_stcore/health")):
        try:
            ok = httpx.get(url, timeout=5).status_code < 500
        except httpx.HTTPError:
            ok = False
        print(f"{name}: {'up' if ok else 'DOWN'}")
        if not ok:
            problems.append(f"{name} is not reachable.")
    for problem in problems:
        print(f"WARNING: {problem}")
    print("Healthy." if not problems else f"{len(problems)} warning(s).")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
