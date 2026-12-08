#!/bin/sh
# Daily backtest refreshes for the hosted (docker compose) stack: the Linux stand-in for the
# Mac's com.tradingsystem.{qqq,spy,xsp}-backtest-refresh LaunchAgents.
#
# Runs in the compose "refresher" service (same image as the backend, scripts mounted
# read-only at /app/scripts). Each refresh runs in its own loop, like a LaunchAgent:
#   * at container start (RunAtLoad) and then every day at 06:15 America/New_York,
#     `python -m scripts.refresh_<name>_backtest --scheduled` catches up through the
#     previous session, waits for today's close + 60/75 min and publishes it;
#   * a failed run is retried every 30 minutes (launchd KeepAlive + ThrottleInterval 1800).
# The scripts work in Eastern time internally; the 06:15 start is computed in ET here, so
# the container's own time zone doesn't matter. Read-only market data: no orders, no app DB.
set -u

JOBS="${REFRESH_JOBS:-qqq spy xsp}"
RETRY_SECONDS="${REFRESH_RETRY_SECONDS:-1800}"

seconds_until_0615_et() {
  python - <<'EOF'
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
et = ZoneInfo("America/New_York")
now = datetime.now(et)
day = now.date() if now.time() < time(6, 15) else now.date() + timedelta(days=1)
print(max(1, int((datetime.combine(day, time(6, 15), et) - now).total_seconds())))
EOF
}

log() { echo "[refresher $(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"; }

run_job() {
  name="$1"
  while :; do
    log "$name: starting scripts.refresh_${name}_backtest --scheduled"
    until python -u -m "scripts.refresh_${name}_backtest" --scheduled; do
      log "$name: run failed; retrying in ${RETRY_SECONDS}s"
      sleep "$RETRY_SECONDS"
    done
    wait_s="$(seconds_until_0615_et)"
    log "$name: done; next run at 06:15 ET (in ${wait_s}s)"
    sleep "$wait_s"
  done
}

cd "${REFRESH_APP_DIR:-/app}" || exit 1
for job in $JOBS; do
  run_job "$job" 2>&1 | while IFS= read -r line; do echo "[$job] $line"; done &
done
wait
