---
tags: [system, status/built]
---
# Missed-scan catch-up

The first piece of [[Supervisor checks]] that is built. [[n8n]] runs the scan at 08:00 on
weekdays, but only if the Mac is awake then, and it never makes up a missed run.

A launchd job on the Mac (`scripts/launchd/scan-catchup.sh`, installed by
`scripts/launch_agent.py install-scheduler`) fills the gap:
- runs at 08:30 on weekdays, then every 30 minutes and at login, until today's scan has run;
- checks that the [[Python API]] answers first, so a brief "dark wake" costs seconds, not 30 minutes;
- asks the API to scan only if no scan has completed since 07:00, so it never double-runs with n8n;
- sends a macOS notification (fixed text, at most once a day each) when it caught up, when the
  scan failed 3 times, when the app is still down at noon, or when the token or the
  [[Safety gates|emergency stop]] blocks it.

Guide: `docs/SCHEDULER.md` (Recovery: launchd).
