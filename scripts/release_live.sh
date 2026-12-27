#!/usr/bin/env bash
# Move the live service's released commit (ADR-0030). Run only by SYSTEM MAINTAINENCE, on
# the user's OK for a named commit, from the LIVE checkout (<repo>-live/scripts/), so the
# released version's own script runs, never a dev branch's. While the live checkout is on
# a commit from before this script (the first switch-over, or after rolling back past
# it), run it from a throwaway worktree at origin/main: it always acts on the main repo,
# its live checkout and the record, wherever it runs from.
#
#   release_live.sh status                    # released, previous, running, newest main
#   release_live.sh release <commit>          # check, then record it and restart
#   release_live.sh rollback --to <commit> [--closed-window]  # back to the previous commit
#   release_live.sh init                      # record what runs now, if there's no record
#                                             # (install_autostart.sh does this too)
#
# The record is ~/Library/Application Support/TradingSystem/released: two lines,
# "released=<sha>" and "previous=<sha>". scripts/run_live.sh starts the released commit at
# every start and never contacts GitHub. The record is replaced in one step (temporary
# file, then rename), so it is never half written.
#
# release <commit>:
#   1. the commit must be on origin/main (fetched first; the last fetch if GitHub is down);
#      the pull requests it puts live are listed;
#   2. the restart window (scripts/release_window.py: the released code's calendar and
#      this machine's clock, never the app) must be open, and no backtest refresh may be
#      running;
#   3. LAST: the record is written and the service restarted. If the restart can't be
#      sent, the old record is put back.
#   Releasing the commit that is already released leaves the record as it is (so the
#   way back isn't lost) and just restarts.
# rollback: steps 2 and 3 with the previous commit, asking neither GitHub nor the app. A
#   running backtest refresh only warns. Inside the closed window (from 09:15 ET to the
#   close + 65 min on a trading day) it needs --closed-window, and the user's OK for that
#   rollback. It is never started from 09:40 to 09:50 ET (checked by the clock alone too,
#   in case the window check can't run), so a restart can't run into 09:45-09:50.
#   A rollback swaps the two commits, so a second one would go FORWARD again: every
#   rollback must name its target (--to <previous commit>, as status shows it). After
#   "NO ANSWER YET" from a rollback, check status first.
#
# The last line says how it ended (exit code in brackets):
#   RELEASED <sha>: trader true                  (0)
#   REFUSED: <why>; nothing changed              (2)
#   RELEASED <sha>: TRADER FALSE ...             (3)  started, but may not trade or Kill
#   NO ANSWER YET: <sha> recorded ...            (4)  restarted, the app isn't answering
#   FAILED: ...                                  (5)
# A session killed between the record and the restart leaves the old version running and
# the next start bringing up the new one: `status` then says "next start runs <commit>".
# Finish the release or roll back the same evening, never overnight.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
# The main repo checkout (not the linked live worktree), wherever this runs from.
ROOT="$(cd "$HERE" && cd "$(git rev-parse --git-common-dir)/.." && pwd)"
LIVE="$ROOT-live"
SUPPORT="$HOME/Library/Application Support/TradingSystem"
RECORD="$SUPPORT/released"
LABEL="com.tradingsystem.web"
HEALTH_URL="http://127.0.0.1:8765/health"
WAIT_SECONDS=180            # a changed commit rebuilds the UI (and npm ci if the lock moved)
PY="$ROOT/.venv/bin/python"
ACTION=""                   # release | rollback, for the last line's advice

say() { echo "[release_live $(date '+%F %T')] $*"; }
finish() { echo "$2"; exit "$1"; }
refuse() { finish 2 "REFUSED: $*; nothing changed"; }
short() { echo "${1:0:7}"; }

record_ok() {   # the launcher's own rule: one released=<sha>, one previous=[<sha>], nothing else
  [[ "$(grep -cE '^released=[0-9a-f]{40}$' "$1")" == 1 ]] \
    && [[ "$(grep -cE '^previous=([0-9a-f]{40})?$' "$1")" == 1 ]] \
    && [[ "$(grep -cvE '^(released|previous)=([0-9a-f]{40})?$' "$1")" == 0 ]]
}

record_get() {   # record_get released|previous -> sha, or empty when unusable: the
                 # launcher's rule, format AND a commit the repo has (git cat-file -e)
  local v
  [[ -f "$RECORD" ]] && record_ok "$RECORD" 2>/dev/null || return 0
  v="$(sed -n "s/^$1=\([0-9a-f]\{40\}\)\$/\1/p" "$RECORD" | head -n 1)"
  [[ -n "$v" ]] && git -C "$ROOT" cat-file -e "$v^{commit}" 2>/dev/null && echo "$v"
  return 0
}

record_state() {   # none | damaged | unknown (well formed, commit not in the repo) | ok
  if [[ ! -e "$RECORD" ]]; then echo none
  elif ! record_ok "$RECORD" 2>/dev/null; then echo damaged
  elif [[ -z "$(record_get released)" ]]; then echo unknown
  else echo ok; fi
}

no_touch_now() {   # 09:40-09:50 ET on a weekday, from the clock alone: no python needed, so it
                   # holds even when the window check can't run (holidays included: harmless)
  local now; now="$(TZ=America/New_York date +%u%H%M)"
  # 10#: "0942" is decimal, not octal
  (( 10#${now:0:1} <= 5 && 10#${now:1} >= 940 && 10#${now:1} < 950 ))
}

LOCKDIR="$SUPPORT/release_live.lock"
take_lock() {   # one release_live.sh at a time (mkdir is atomic; no flock(1) on macOS)
  local other age
  mkdir -p "$SUPPORT"
  if ! mkdir "$LOCKDIR" 2>/dev/null; then
    other="$(cat "$LOCKDIR/pid" 2>/dev/null)"
    if [[ -z "$other" ]]; then
      # Another run may be between its mkdir and writing its pid: busy unless it's old.
      age=$(( $(date +%s) - $(stat -f %m "$LOCKDIR" 2>/dev/null || stat -c %Y "$LOCKDIR" 2>/dev/null || echo 0) ))
      [[ $age -gt 60 ]] || refuse "another release_live.sh is starting (lock $LOCKDIR)"
    elif kill -0 "$other" 2>/dev/null && ps -p "$other" -o command= 2>/dev/null | grep -q release_live; then
      refuse "another release_live.sh (pid $other) is running (lock $LOCKDIR)"
    fi
    say "removing a stale lock $LOCKDIR (pid ${other:-none} isn't a running release_live.sh)"
    rm -rf "$LOCKDIR"
    mkdir "$LOCKDIR" 2>/dev/null || refuse "couldn't take the lock $LOCKDIR"
  fi
  echo $$ > "$LOCKDIR/pid.tmp" && mv -f "$LOCKDIR/pid.tmp" "$LOCKDIR/pid"
  trap 'rm -rf "$LOCKDIR"; rm -f "$RECORD.undo"' EXIT
  trap 'exit 130' INT TERM HUP
}

record_keep() {   # keep the record as it is now, to put back exactly if the restart fails
  rm -f "$RECORD.undo"
  [[ -e "$RECORD" ]] && cp -p "$RECORD" "$RECORD.undo"
  return 0
}

record_putback() {   # the record as it was before this run (the same bytes, damaged or not)
  if [[ -e "$RECORD.undo" ]]; then mv -f "$RECORD.undo" "$RECORD"; else rm -f "$RECORD"; fi
}

record_write() {   # record_write <released> <previous>: one step, never half written
  mkdir -p "$SUPPORT"
  local tmp="$RECORD.tmp.$$"
  printf 'released=%s\nprevious=%s\n' "$1" "$2" > "$tmp" || { rm -f "$tmp"; return 1; }
  sync
  mv -f "$tmp" "$RECORD" || { rm -f "$tmp"; return 1; }
  sync
}

running_sha() { git -C "$LIVE" rev-parse --verify --quiet 'HEAD^{commit}' 2>/dev/null; }

window() {   # prints the window line; returns 0 open, 1 closed, 2 no-touch
  local out rc
  # A throwaway database URL: the calendar module needs none, and nothing it imports may
  # ever open the real one from here.
  out="$(DATABASE_URL="sqlite+aiosqlite:///:memory:" "$PY" "$HERE/release_window.py" "$LIVE/backend" 2>&1)"; rc=$?
  if [[ $rc -gt 2 || -z "$out" ]]; then
    echo "closed: the window check itself failed ($out)"; return 1
  fi
  echo "$out"; return $rc
}

refresh_running() {   # a backtest refresh run (QQQ, XSP or the comparison, #258) is alive
  pgrep -f 'scripts\.refresh_(qqq|xsp|comparison)_backtest' >/dev/null 2>&1
}

service_pid() {   # the web service's current pid from launchd, or empty
  launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | sed -n 's/^[[:space:]]*pid = \([0-9][0-9]*\)$/\1/p' | head -n 1
}

restart_and_check() {   # restart_and_check <sha> <old released> <old previous>
  local sha="$1" body i old_pid pid
  old_pid="$(service_pid)"
  say "restarting $LABEL onto $(short "$sha")"
  if ! launchctl kickstart -k "gui/$(id -u)/$LABEL"; then
    record_putback
    finish 5 "FAILED: the restart couldn't be sent; the record is as it was before; still on $(short "$(running_sha)")"
  fi
  for ((i = 0; i < WAIT_SECONDS; i += 3)); do
    sleep 3
    # Only a NEW process counts: the old one may still answer for a moment.
    pid="$(service_pid)"
    [[ -n "$old_pid" && ( -z "$pid" || "$pid" == "$old_pid" ) ]] && continue
    body="$(curl -s -m 3 "$HEALTH_URL" 2>/dev/null)" || body=""
    [[ "$body" == *'"status":"ok"'* ]] || continue
    if [[ "$(running_sha)" != "$sha" ]]; then
      record_putback
      finish 5 "FAILED: the service started $(short "$(running_sha)"), not $(short "$sha"); the record is as it was before. Run status"
    fi
    if [[ "$body" == *'"trader":true'* ]]; then
      finish 0 "RELEASED $(short "$sha"): trader true"
    fi
    finish 3 "RELEASED $(short "$sha"): TRADER FALSE - it can't trade or Kill; read trader_reason in /api/system/status and consider rollback"
  done
  if [[ "$ACTION" == rollback ]]; then
    finish 4 "NO ANSWER YET: $(short "$sha") recorded and restarted, but the app isn't answering after ${WAIT_SECONDS}s (it may be waiting for the network). Check the log, then status; don't run rollback again (it would swap back)"
  fi
  finish 4 "NO ANSWER YET: $(short "$sha") recorded and restarted, but the app isn't answering after ${WAIT_SECONDS}s (it may be waiting for the network). Check the log and status, then consider rollback"
}

cmd_status() {
  local rel prev run newest
  rel="$(record_get released)"; prev="$(record_get previous)"; run="$(running_sha)"
  if GIT_TERMINAL_PROMPT=0 GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=20 \
      git -C "$ROOT" fetch --quiet origin main 2>/dev/null; then
    newest="$(git -C "$ROOT" rev-parse --short origin/main 2>/dev/null)"
  else
    newest="$(git -C "$ROOT" rev-parse --short origin/main 2>/dev/null) (last fetched; GitHub not reached)"
  fi
  case "$(record_state)" in
    none) echo "record:   NONE ($RECORD)" ;;
    damaged) echo "record:   DAMAGED ($RECORD)" ;;
    unknown) echo "record:   names a commit the repo doesn't have ($RECORD): the launcher ignores it" ;;
  esac
  echo "released: ${rel:-none}"
  echo "previous: ${prev:-none}"
  echo "running:  ${run:-unknown} (the live checkout, $LIVE)"
  echo "newest:   origin/main $newest"
  if [[ -n "$rel" && "$rel" != "$run" ]]; then
    echo "next start runs $(short "$rel") (the record differs from what is running: finish the release or roll back this evening)"
  elif [[ -n "$rel" ]]; then
    echo "next start runs $(short "$rel") (the same as now)"
  else
    echo "next start runs the live checkout's commit $(short "$run") (no usable record)"
  fi
}

cmd_release() {
  local want sha rel prev line rc prs
  want="${1:-}"; [[ -n "$want" ]] || refuse "name the commit: release_live.sh release <commit>"
  if ! GIT_TERMINAL_PROMPT=0 GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=20 \
      git -C "$ROOT" fetch --quiet origin main; then
    say "WARNING: GitHub not reached; checking against the last fetched origin/main"
  fi
  sha="$(git -C "$ROOT" rev-parse --verify --quiet "$want^{commit}")" || refuse "$want isn't a commit in the repo"
  git -C "$ROOT" merge-base --is-ancestor "$sha" origin/main || refuse "$(short "$sha") isn't on origin/main"
  rel="$(record_get released)"; prev="$(record_get previous)"
  no_touch_now && refuse "it's 09:40-09:50 ET (by the clock alone): nothing is started then"
  line="$(window)"; rc=$?
  say "window: $line"
  [[ $rc -eq 0 ]] || refuse "the restart window isn't open ($line)"
  refresh_running && refuse "a backtest refresh is running; try again when it has finished"
  if [[ -n "$rel" ]] && prs="$(git -C "$ROOT" log --first-parent --format='  %s' "$rel..$sha" 2>/dev/null \
      | grep -E 'Merge pull request #[0-9]+')"; then
    say "this puts live:"; echo "$prs"
  fi
  record_keep
  if [[ "$sha" == "$rel" ]]; then
    say "$(short "$sha") is already released: the record stays as it is"
  else
    # A missing or damaged record has no "released": the way back is then what runs now.
    local back="$rel"
    [[ -n "$back" ]] || back="$(running_sha)"
    [[ "$back" == "$sha" ]] && back=""
    record_write "$sha" "$back" || finish 5 "FAILED: couldn't write the record; nothing changed"
    say "recorded $(short "$sha") (previous $(short "${back:-none}"))"
  fi
  restart_and_check "$sha" "$rel" "$prev"
}

cmd_rollback() {
  local closed_ok="" to="" rel prev line rc
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --closed-window) closed_ok=1; shift ;;
      --to) to="${2:-}"; shift 2 || shift ;;
      *) refuse "unknown option $1" ;;
    esac
  done
  rel="$(record_get released)"; prev="$(record_get previous)"
  [[ -n "$prev" ]] || refuse "the record has no previous commit to go back to"
  git -C "$ROOT" cat-file -e "$prev^{commit}" 2>/dev/null || refuse "the previous commit $(short "$prev") isn't in the repo"
  # Every rollback names where it goes. A rollback swaps the two commits, so a second one
  # would go FORWARD again to the version just rolled back from: never without saying so.
  if [[ -z "$to" ]]; then
    if [[ -n "$rel" ]] && git -C "$ROOT" merge-base --is-ancestor "$rel" "$prev" 2>/dev/null; then
      refuse "say where to go. CAREFUL: the previous commit $(short "$prev") is NEWER than the released $(short "$rel"), so this would go FORWARD (as after an earlier rollback). Check status first; to do it anyway, name it with --to"
    fi
    refuse "say where to go: this would go from $(short "${rel:-?}") back to $(short "$prev"). Check that's the version you want (status), then run: release_live.sh rollback --to $(short "$prev")"
  fi
  [[ "$prev" == "$to"* && ${#to} -ge 7 ]] || refuse "--to $to isn't the previous commit $(short "$prev"); check status"
  no_touch_now && refuse "it's 09:40-09:50 ET (by the clock alone): a rollback isn't started from 09:40, so it can't run into 09:45-09:50"
  line="$(window)"; rc=$?
  say "window: $line"
  if [[ $rc -eq 2 ]]; then
    refuse "it's 09:40-09:50 ET: a rollback isn't started from 09:40, so it can't run into 09:45-09:50"
  elif [[ $rc -ne 0 && -z "$closed_ok" ]]; then
    refuse "the restart window is closed ($line); a rollback now needs --closed-window and the user's OK for it"
  fi
  refresh_running && say "WARNING: a backtest refresh is running; rolling back anyway (check its next run)"
  record_keep
  record_write "$prev" "$rel" || finish 5 "FAILED: couldn't write the record; nothing changed"
  say "recorded $(short "$prev") (previous $(short "${rel:-none}"))"
  restart_and_check "$prev" "$rel" "$prev"
}

cmd_init() {
  local run
  [[ -e "$RECORD" ]] && refuse "a record already exists ($RECORD); use status"
  run="$(running_sha)" || refuse "the live checkout $LIVE can't be read"
  [[ -n "$run" ]] || refuse "the live checkout $LIVE can't be read"
  record_write "$run" "" || finish 5 "FAILED: couldn't write the record"
  finish 0 "RECORDED $(short "$run") (what runs now); nothing restarted"
}

case "${1:-}" in
  status) cmd_status ;;
  release) shift; ACTION=release; take_lock; cmd_release "$@" ;;
  rollback) shift; ACTION=rollback; take_lock; cmd_rollback "$@" ;;
  init) take_lock; cmd_init ;;
  *) echo "usage: release_live.sh status | release <commit> | rollback --to <commit> [--closed-window] | init" >&2; exit 1 ;;
esac
