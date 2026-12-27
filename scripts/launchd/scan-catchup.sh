#!/bin/sh
# Job Hunter: catch up a missed weekday discovery scan, and tell the owner when it cannot.
#
# Installed by `scripts/launch_agent.py install-scheduler` into
# ~/Library/Application Support/YuvrajAIJobHunter (macOS does not let launchd run files inside
# ~/Documents). launchd starts it at 08:30 on weekdays, every 30 minutes, and at login. It acts
# only on weekdays between 08:15 (n8n's 08:00 run goes first) and 23:00, and only until today's
# scan has completed. The scan itself is the API's idempotent /api/v1/scan/scheduled, asked to
# skip when any scan completed since 07:00 today, so n8n and this job never double-run.
#
# Why it exists: n8n's cron does not make up a run missed while the Mac slept, and launchd can
# fire a calendar job during a "dark wake" (a maintenance wake-up while the Mac stays asleep and
# Docker is frozen). A quick health check first means such an attempt costs seconds and is simply
# retried 30 minutes later.
#
# Alerts are macOS notifications with fixed text (nothing from the network is shown), each at
# most once a day: a catch-up ran, the scan failed 3 times, the app is still down at noon, or the
# scan is blocked (API token, emergency stop).
#
# Usage: scan-catchup.sh <api-base-url> <header-file-or-empty> <state-dir>
# Test hooks: CATCHUP_NOW="YYYY-MM-DD HH:MM <ISO weekday 1-7>", CATCHUP_NOTIFY_CMD=<command>.
set -u
umask 077
PATH=/usr/bin:/bin:/usr/sbin:/sbin

API="${1:?usage: scan-catchup.sh <api-base-url> <header-file-or-empty> <state-dir>}"
HEADER_FILE="${2:-}"
STATE_DIR="${3:?usage: scan-catchup.sh <api-base-url> <header-file-or-empty> <state-dir>}"
SCAN_TIMEOUT="${CATCHUP_SCAN_TIMEOUT:-1200}"
FIRST_MINUTE=495   # 08:15
LAST_MINUTE=1380   # 23:00
ALERT_MINUTE=720   # 12:00: the app is still unreachable, tell the owner
SINCE_MINUTE=420   # 07:00: a scan completed after this counts as today's
MAX_FAILURES=3

if [ -n "${CATCHUP_NOW:-}" ]; then
  # shellcheck disable=SC2086 # deliberate word splitting of "date time weekday"
  set -- $CATCHUP_NOW
  TODAY=$1; CLOCK=$2; WEEKDAY=$3
else
  TODAY=$(date +%Y-%m-%d); CLOCK=$(date +%H:%M); WEEKDAY=$(date +%u)
fi
HOUR=${CLOCK%%:*}; MINUTE=${CLOCK#*:}
HOUR=${HOUR#0}; MINUTE=${MINUTE#0}   # "08" would be read as octal
NOW_MINUTE=$(( ${HOUR:-0} * 60 + ${MINUTE:-0} ))

log() { printf '%s %s\n' "$TODAY $CLOCK" "$*"; }

notify() {
  log "ALERT: $1"
  if [ -n "${CATCHUP_NOTIFY_CMD:-}" ]; then
    "$CATCHUP_NOTIFY_CMD" "$1" || true
  else
    /usr/bin/osascript -e "display notification \"$1\" with title \"Job Hunter\"" >/dev/null 2>&1 || true
  fi
}

[ "$WEEKDAY" -ge 1 ] && [ "$WEEKDAY" -le 5 ] || exit 0
[ "$NOW_MINUTE" -ge "$FIRST_MINUTE" ] && [ "$NOW_MINUTE" -lt "$LAST_MINUTE" ] || exit 0

# ------------------------------------------------------------------ today's state
mkdir -p "$STATE_DIR" && chmod 700 "$STATE_DIR"
STATE_FILE="$STATE_DIR/catchup.state"
STATUS=pending; FAILURES=0; TOLD_FAILED=0; TOLD_DOWN=0
if [ -f "$STATE_FILE" ]; then
  read -r S_DATE S_STATUS S_FAILURES S_TOLD_FAILED S_TOLD_DOWN < "$STATE_FILE" || true
  if [ "${S_DATE:-}" = "$TODAY" ]; then
    case "${S_STATUS:-}" in pending|done|stopped) STATUS=$S_STATUS ;; esac
    case "${S_FAILURES:-}" in ''|*[!0-9]*) ;; *) FAILURES=$S_FAILURES ;; esac
    [ "${S_TOLD_FAILED:-0}" = 1 ] && TOLD_FAILED=1
    [ "${S_TOLD_DOWN:-0}" = 1 ] && TOLD_DOWN=1
  fi
fi
save_state() {
  printf '%s %s %s %s %s\n' "$TODAY" "$STATUS" "$FAILURES" "$TOLD_FAILED" "$TOLD_DOWN" > "$STATE_FILE.tmp" \
    && mv "$STATE_FILE.tmp" "$STATE_FILE"
}
[ "$STATUS" = pending ] || exit 0

if [ -n "$HEADER_FILE" ] && [ ! -r "$HEADER_FILE" ]; then
  STATUS=stopped; save_state
  notify "No job scan today: the scheduler's API credential file is missing. Reinstall it (docs/SCHEDULER.md)."
  exit 0
fi

# ------------------------------------------------------------------ is the app up?
HEALTH=$(curl -q --silent --output /dev/null --write-out '%{http_code}' --max-time 10 "$API/api/v1/health" 2>/dev/null) || true
if [ "$HEALTH" != 200 ]; then
  log "app not responding (HTTP ${HEALTH:-000}); will retry"
  if [ "$NOW_MINUTE" -ge "$ALERT_MINUTE" ] && [ "$TOLD_DOWN" = 0 ]; then
    TOLD_DOWN=1
    notify "Today's job scan has not run: the Job Hunter app is not responding. Open OrbStack (Docker) and check it."
  fi
  save_state
  exit 0
fi

# ------------------------------------------------------------------ scan, unless one ran today
SINCE_HOURS=$(awk -v now="$NOW_MINUTE" -v since="$SINCE_MINUTE" \
  'BEGIN { h = (now - since) / 60; if (h < 0.5) h = 0.5; printf "%.2f", h }')
URL="$API/api/v1/scan/scheduled?min_interval_hours=$SINCE_HOURS"
BODY="$STATE_DIR/scan-response.json"
if [ -n "$HEADER_FILE" ]; then
  CODE=$(curl -q --silent --output "$BODY" --write-out '%{http_code}' --max-time "$SCAN_TIMEOUT" \
    -H "@$HEADER_FILE" -X POST "$URL" 2>/dev/null) || true
else
  CODE=$(curl -q --silent --output "$BODY" --write-out '%{http_code}' --max-time "$SCAN_TIMEOUT" \
    -X POST "$URL" 2>/dev/null) || true
fi
SKIPPED=0
grep -Eq '"skipped"[[:space:]]*:[[:space:]]*true' "$BODY" 2>/dev/null && SKIPPED=1
rm -f "$BODY"

case "$CODE" in
  200)
    STATUS=done
    if [ "$SKIPPED" = 1 ]; then
      log "today's scan had already run; nothing to do"
    else
      notify "Today's 08:00 job scan had not run (the Mac was probably asleep), so it ran at $CLOCK."
    fi
    ;;
  401|403)
    STATUS=stopped
    notify "No job scan today: the scheduler's API token was refused. Create a new one (docs/SCHEDULER.md)."
    ;;
  423)
    STATUS=stopped
    notify "No job scan today: the emergency stop is on."
    ;;
  *)
    FAILURES=$((FAILURES + 1))
    log "scan failed (HTTP ${CODE:-000}), attempt $FAILURES; will retry"
    if [ "$FAILURES" -ge "$MAX_FAILURES" ] && [ "$TOLD_FAILED" = 0 ]; then
      TOLD_FAILED=1
      notify "Today's job scan failed $FAILURES times. Open the dashboard (Agents and Source health tabs)."
    fi
    ;;
esac
save_state
exit 0
