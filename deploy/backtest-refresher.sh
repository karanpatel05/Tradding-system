#!/bin/sh
# The one backtest-refresh service for every strategy, on the Mac and on the VPS:
#   * Mac: the com.tradingsystem.backtest-refresh LaunchAgent
#     (scripts/install_backtest_refresh.py), run from the live checkout;
#   * VPS: the docker compose "refresher" service (same image as the backend, scripts
#     mounted read-only at /app/scripts).
#
# Each strategy (REFRESH_JOBS, default "qqq xsp comparison"; SPY is retired) runs in its own loop, so one job's
# failure or long wait never blocks the others:
#   * at start (login, container start) and then every day at 06:15 America/New_York,
#     `$PYTHON -m scripts.refresh_<name>_backtest --scheduled` runs. Each script keeps its
#     own timing rules and its own lock: QQQ catches up and publishes at close + 60 min;
#     XSP publishes at close + 75 min and does no work inside its quiet window; comparison
#     (the Backtests tab) publishes at close + 90 min, after both;
#   * a failed run is retried every 30 minutes (REFRESH_RETRY_SECONDS);
#   * the wait for 06:15 is checked against the wall clock every 5 minutes, so a Mac that
#     slept through 06:15 catches up within 5 minutes of waking.
# Output lines are prefixed with the job name. Read-only market data: no orders, no app DB.
set -u

JOBS="${REFRESH_JOBS:-qqq xsp comparison}"
RETRY_SECONDS="${REFRESH_RETRY_SECONDS:-1800}"
PYTHON="${PYTHON:-python}"
CHECK_SECONDS=300

next_0615_et_epoch() {
  "$PYTHON" - <<'EOF'
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
et = ZoneInfo("America/New_York")
now = datetime.now(et)
day = now.date() if now.time() < time(6, 15) else now.date() + timedelta(days=1)
print(int(datetime.combine(day, time(6, 15), et).timestamp()))
EOF
}

log() { echo "[refresher $(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"; }

wait_until() {   # sleep in short steps against the wall clock (survives a Mac's sleep)
  while [ "$(date +%s)" -lt "$1" ]; do
    left=$(( $1 - $(date +%s) ))
    [ "$left" -gt "$CHECK_SECONDS" ] && left=$CHECK_SECONDS
    [ "$left" -gt 0 ] && sleep "$left"
  done
}

run_job() {
  name="$1"
  while :; do
    log "$name: starting scripts.refresh_${name}_backtest --scheduled"
    until "$PYTHON" -u -m "scripts.refresh_${name}_backtest" --scheduled; do
      log "$name: run failed; retrying in ${RETRY_SECONDS}s"
      sleep "$RETRY_SECONDS"
    done
    target="$(next_0615_et_epoch)" || target=""
    case "$target" in
      ""|*[!0-9]*)   # never a hot loop if the ET calculation fails
        log "$name: could not compute 06:15 ET; next run in ${RETRY_SECONDS}s"
        target=$(( $(date +%s) + RETRY_SECONDS ));;
      *) log "$name: done; next run at 06:15 ET (in $(( target - $(date +%s) ))s)";;
    esac
    wait_until "$target"
  done
}

cd "${REFRESH_APP_DIR:-/app}" || exit 1
for job in $JOBS; do
  run_job "$job" 2>&1 | while IFS= read -r line; do echo "[$job] $line"; done &
done
wait
