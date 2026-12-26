#!/usr/bin/env bash
# Install a macOS LaunchAgent (com.tradingsystem.web) that runs this project's backend
# server — API + built UI on http://127.0.0.1:8765 — on login (quietly, no browser) and
# restarts it if it exits. Re-running it replaces the agent (e.g. after moving the repo).
#
# It serves the RELEASED commit (ADR-0030): scripts/run_live.sh keeps a service-owned
# worktree (<repo>-live, detached) and puts it on the commit in the release record
# (~/Library/Application Support/TradingSystem/released) at every start, without contacting
# GitHub. So neither switching branches in the dev checkout nor merging to main changes what
# the server runs; only scripts/release_live.sh does. Data (.env, trading.db, data_cache)
# stays in the repo's backend/. If there is no release record yet (the first install of
# this launcher), it records the commit the live checkout is on now, so the service comes
# back on the same commit; an existing record is never touched.
#
#   ./scripts/install_autostart.sh                   # keep the installed host and account mode
#   ./scripts/install_autostart.sh --account-mode live  # change the mode (user's OK only)
#   RUN_WEB_HOST=0.0.0.0 ./scripts/install_autostart.sh   # also reachable on the LAN
#   ./scripts/uninstall_autostart.sh                 # stop + remove it
#
# LAN mode uses plain HTTP. Anyone who can reach it can view account data and operate
# the trading controls. Use the Docker stack's Caddy TLS + Basic Auth for remote access.
#
# Order routing is not set here: ENABLE_LIVE_ORDERS comes only from backend/.env
# (default true = Alpaca PAPER, and only with paper keys + the paper host). An env var in
# this plist would override that file, so don't add one.
#
# NOTE: don't also run `./scripts/run_web.sh` manually while the agent is active —
# they'd both want port 8765. The agent becomes the single managing process.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
# The main repo checkout (not a linked worktree), even when run from a worktree.
ROOT="$(cd "$HERE" && cd "$(git rev-parse --git-common-dir)/.." && pwd)"
LABEL="com.tradingsystem.web"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOGDIR="$HOME/Library/Logs"
GUI="gui/$(id -u)"
# Keep the currently installed host (e.g. LAN 0.0.0.0) unless RUN_WEB_HOST is given.
# (PlistBuddy prints its "Does Not Exist" errors to stdout: keep its output only on success.)
CURRENT_HOST="$(/usr/libexec/PlistBuddy -c 'Print :EnvironmentVariables:RUN_WEB_HOST' "$PLIST" 2>/dev/null)" || CURRENT_HOST=""
HOST="${RUN_WEB_HOST:-${CURRENT_HOST:-127.0.0.1}}"
# Keep the installed account mode. Only an explicit `--account-mode paper|live` (SYSTEM
# MAINTAINENCE, on the user's OK) changes it; an ALPACA_ACCOUNT_MODE exported in the
# shell is ignored, so it can never switch a live service by accident.
CURRENT_MODE="$(/usr/libexec/PlistBuddy -c 'Print :EnvironmentVariables:ALPACA_ACCOUNT_MODE' "$PLIST" 2>/dev/null)" || CURRENT_MODE=""
MODE="${CURRENT_MODE:-paper}"
case "$#:${1:-}" in
  0:) ;;
  2:--account-mode) MODE="$2" ;;
  *) echo "usage: install_autostart.sh [--account-mode paper|live]" >&2; exit 1 ;;
esac
case "$MODE" in paper|live) ;; *) echo "--account-mode must be paper or live" >&2; exit 1 ;; esac
if [[ -n "${ALPACA_ACCOUNT_MODE:-}" && "$ALPACA_ACCOUNT_MODE" != "$MODE" ]]; then
  echo "==> NOTE: ALPACA_ACCOUNT_MODE=$ALPACA_ACCOUNT_MODE in this shell is ignored; keeping $MODE" >&2
  echo "    (use --account-mode to change it)." >&2
fi
# The service serves the released commit from its own worktree (see scripts/run_live.sh).
# The launcher is copied outside the repo so it works whatever branch ROOT is on.
LIVE="$ROOT-live"
SUPPORT="$HOME/Library/Application Support/TradingSystem"
LAUNCHER="$SUPPORT/run_live.sh"

# The launcher comes from this checkout: only code that is on origin/main, never a dev
# branch's. (Run it from a worktree at origin/main.)
SRC="$(git -C "$HERE" rev-parse HEAD)"
git -C "$HERE" merge-base --is-ancestor "$SRC" origin/main 2>/dev/null || {
  echo "Refusing: this checkout ($(git -C "$HERE" rev-parse --short HEAD)) isn't on origin/main;" >&2
  echo "install from a worktree at origin/main." >&2
  exit 1; }
# Installing (re)starts the service: only while the restart window is open (ADR-0007), on a
# first install too. 09:40-09:50 ET is refused by the clock alone as well.
NOW="$(TZ=America/New_York date +%u%H%M)"
if (( 10#${NOW:0:1} <= 5 && 10#${NOW:1} >= 940 && 10#${NOW:1} < 950 )); then
  echo "Refusing: it's 09:40-09:50 ET; nothing changed." >&2; exit 1
fi
RC=0
WINDOW="$(DATABASE_URL="sqlite+aiosqlite:///:memory:" "$ROOT/.venv/bin/python" "$HERE/release_window.py" "$LIVE/backend" 2>&1)" || RC=$?
if [[ $RC -ne 0 ]]; then
  echo "Refusing: the restart window isn't open (${WINDOW:-the window check failed}); nothing changed." >&2
  exit 1
fi

mkdir -p "$HOME/Library/LaunchAgents" "$LOGDIR" "$SUPPORT/backups"
# Keep the launcher and plist being replaced, to undo this install.
STAMP="$(date +%Y%m%d-%H%M%S)"
[[ -e "$LAUNCHER" ]] && cp -p "$LAUNCHER" "$SUPPORT/backups/run_live.sh.before-install-$STAMP"
[[ -e "$PLIST" ]] && cp -p "$PLIST" "$SUPPORT/backups/$LABEL.plist.before-install-$STAMP"
# The COMMITTED launcher of that commit, never a locally edited working copy.
git -C "$HERE" show "$SRC:scripts/run_live.sh" > "$LAUNCHER.tmp.$$"
install -m 0755 "$LAUNCHER.tmp.$$" "$LAUNCHER" && rm -f "$LAUNCHER.tmp.$$"
echo "==> Installed the launcher from ${SRC:0:7} (backups: $SUPPORT/backups/*.before-install-$STAMP)"
echo "    host $HOST, account mode $MODE"

# ADR-0030: the release record. Written here only when there is none, with the commit
# that runs now; afterwards only scripts/release_live.sh moves it.
RECORD="$SUPPORT/released"
if [[ ! -e "$RECORD" ]]; then
  if RUNNING="$(git -C "$LIVE" rev-parse --verify --quiet 'HEAD^{commit}' 2>/dev/null)"; then
    printf 'released=%s\nprevious=\n' "$RUNNING" > "$RECORD.tmp.$$" && mv -f "$RECORD.tmp.$$" "$RECORD"
    echo "==> Recorded the commit that runs now as released: ${RUNNING:0:7}"
  else
    echo "==> WARNING: no release record and no live checkout at $LIVE: the service won't" >&2
    echo "    start until one exists (scripts/release_live.sh release <commit>)." >&2
  fi
else
  KEPT="$(sed -n 's/^released=//p' "$RECORD")"
  echo "==> Release record kept: ${KEPT:0:7}"
  NOWRUN="$(git -C "$LIVE" rev-parse --verify --quiet 'HEAD^{commit}' 2>/dev/null || true)"
  if [[ -n "$NOWRUN" && "$KEPT" != "$NOWRUN" ]]; then
    echo "==> WARNING: the record names ${KEPT:0:7} but the live checkout is on ${NOWRUN:0:7}:" >&2
    echo "    the restart now starts ${KEPT:0:7}. If that's not intended, stop and run release_live.sh status." >&2
  fi
fi

cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>$LAUNCHER</string>
  </array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>RUN_WEB_OPEN</key><string>0</string>
    <key>RUN_WEB_HOST</key><string>$HOST</string>
    <key>TS_REPO</key><string>$ROOT</string>
    <key>TS_LIVE</key><string>$LIVE</string>
    <key>ALPACA_ACCOUNT_MODE</key><string>$MODE</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>15</integer>
  <key>StandardOutPath</key><string>$LOGDIR/trading-system.out.log</string>
  <key>StandardErrorPath</key><string>$LOGDIR/trading-system.err.log</string>
</dict>
</plist>
PLIST

echo "==> Wrote $PLIST"

# Reload cleanly: bootout if already loaded (ignore errors), then bootstrap.
launchctl bootout "$GUI" "$PLIST" 2>/dev/null || true
# launchd keeps the old job until its process has stopped (the app takes a few seconds):
# retry for about 30 s, so the service is never left unloaded.
for attempt in $(seq 1 30); do
  launchctl bootstrap "$GUI" "$PLIST" 2>/dev/null && break
  [[ $attempt -lt 30 ]] || { echo "Could not load $PLIST after 30 s: run launchctl bootstrap $GUI $PLIST" >&2; exit 1; }
  sleep 1
done
launchctl enable "$GUI/$LABEL" 2>/dev/null || true

echo "==> Loaded LaunchAgent '$LABEL' (starts on login, restarts on exit)."
echo "    Serves the released commit (~/Library/Application Support/TradingSystem/released) from $LIVE."
echo "    To put a merged commit live: $LIVE/scripts/release_live.sh release <commit> (on the user's OK)"
echo "    Logs: $LOGDIR/trading-system.{out,err}.log"
echo "    Status: launchctl print $GUI/$LABEL | head"
echo "    Server: http://127.0.0.1:8765  (give it a few seconds to boot)"
if [[ "$HOST" == "0.0.0.0" ]]; then
  LAN_IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || true)"
  echo "    LAN:    http://${LAN_IP:-<this-mac-ip>}:8765  or  http://$(scutil --get LocalHostName).local:8765"
fi
