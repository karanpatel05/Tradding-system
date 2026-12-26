#!/usr/bin/env bash
# LaunchAgent entry point: run the RELEASED commit (ADR-0030), whatever branch the dev
# checkout happens to be on and however far `main` has moved.
#
# Keeps a dedicated, service-owned git worktree (detached) next to the repo and, at every
# start (a restart, a crash, a reboot, a login), puts it on the commit named in the
# release record, ~/Library/Application Support/TradingSystem/released. It never
# contacts GitHub. Only SYSTEM MAINTAINENCE moves the record, with
# scripts/release_live.sh (status | release <commit> | rollback), on the user's OK.
# If the record is missing, damaged or names a commit the repo doesn't have, it starts
# the commit the live checkout is already on (normally the one that ran last), never the
# newest main, and passes the problem to the app (TS_RELEASE_PROBLEM: record_missing or
# record_unusable; the detail goes to the log), which alerts. If
# the checkout can't be read either, nothing starts.
#
# It then rebuilds the UI when the commit changed and runs the app against the repo's
# real data: backend/.env (symlinked, so API-tab writes still land in the repo's file),
# trading.db / trading-live.db, data_cache and the session store.
#
# Installed (copied outside the repo) by scripts/install_autostart.sh, so it works no
# matter which branch the repo is on. Env: TS_REPO (required), TS_LIVE, RUN_WEB_HOST,
# RUN_WEB_OPEN, ALPACA_ACCOUNT_MODE (paper | live; unset = paper).
#
# The live worktree is NOT for editing: local changes there are discarded on start.
set -euo pipefail

REPO="${TS_REPO:?TS_REPO must point at the repo checkout}"
LIVE="${TS_LIVE:-$REPO-live}"
RECORD="$HOME/Library/Application Support/TradingSystem/released"
log() { echo "[run_live $(date '+%F %T')] $*"; }

# The release record: two lines, "released=<40-hex sha>" and "previous=<sha or empty>",
# replaced in one step by release_live.sh. Anything else counts as damaged.
record_ok() {   # exactly one released=<sha> line, one previous=[<sha>] line, nothing else
  [[ "$(grep -cE '^released=[0-9a-f]{40}$' "$1")" == 1 ]] \
    && [[ "$(grep -cE '^previous=([0-9a-f]{40})?$' "$1")" == 1 ]] \
    && [[ "$(grep -cvE '^(released|previous)=([0-9a-f]{40})?$' "$1")" == 0 ]]
}
RECORDED=""
PROBLEM=""        # a fixed code for the app (record_missing | record_unusable); detail in the log
DETAIL=""
if [[ ! -e "$RECORD" ]]; then
  PROBLEM="record_missing"; DETAIL="no release record ($RECORD)"
elif ! record_ok "$RECORD" 2>/dev/null; then
  PROBLEM="record_unusable"; DETAIL="the release record is damaged"
else
  RECORDED="$(sed -n 's/^released=//p' "$RECORD")"
  if ! git -C "$REPO" cat-file -e "$RECORDED^{commit}" 2>/dev/null; then
    PROBLEM="record_unusable"; DETAIL="the release record names ${RECORDED:0:7}, which the repo doesn't have"
    RECORDED=""
  fi
fi

if [[ -n "$RECORDED" ]]; then
  TARGET="$RECORDED"
elif [[ -e "$LIVE/.git" ]] && TARGET="$(git -C "$LIVE" rev-parse --verify --quiet 'HEAD^{commit}')"; then
  DETAIL="$DETAIL: started the live checkout's commit ${TARGET:0:7} instead"
  log "WARNING: $DETAIL ($PROBLEM)"
else
  log "ERROR: ${DETAIL:-no usable release record}, and the live checkout $LIVE can't be read; not starting"
  exit 1
fi

if [[ ! -e "$LIVE/.git" ]]; then
  log "creating live worktree $LIVE (detached at ${TARGET:0:7})"
  # -f -f: also when a locked checkout was deleted by hand (git still lists it).
  git -C "$REPO" worktree add -f -f --detach "$LIVE" "$TARGET"
fi
# Locked so `git worktree prune` and clean-ups never remove the service's checkout
# (a no-op when it already is).
git -C "$REPO" worktree lock --reason "the live service's checkout (ADR-0030)" "$LIVE" 2>/dev/null || true

# Pin to $TARGET. --force: this tree is service-owned.
git -C "$LIVE" checkout --quiet --force --detach "$TARGET"
git -C "$LIVE" clean -fdq          # untracked, non-ignored leftovers only
SHA="$(git -C "$LIVE" rev-parse HEAD)"
if [[ -n "$RECORDED" ]]; then
  log "serving released commit ${SHA:0:7}"
else
  log "serving ${SHA:0:7} (NOT the release record: $DETAIL)"
fi
# For the app's /api/system/status release block (ADR-0030): what THIS start did. A record
# changed later (a release killed before its restart) only shows in release_live.sh status.
export TS_RELEASE_RUNNING="$SHA"
export TS_RELEASE_RECORDED="$RECORDED"
export TS_RELEASE_PROBLEM="$PROBLEM"

# Shared, git-ignored runtime pieces live in the repo.
ln -sfn "$REPO/backend/.env" "$LIVE/backend/.env"
# Live mode's keys: a file the user creates by hand (0600) in the repo's backend/. The app
# reads it there through TS_REPO (never a symlink, which it refuses). Never read here.
rm -f "$LIVE/backend/.env.live"
ln -sfn "$REPO/.venv" "$LIVE/.venv"

# Frontend: reinstall deps when the lockfile changes; rebuild when the commit changes.
FE="$LIVE/frontend"
LOCK_SHA="$(shasum "$FE/package-lock.json" | cut -d' ' -f1)"
if [[ ! -d "$FE/node_modules" || "$(cat "$FE/node_modules/.lock-sha" 2>/dev/null)" != "$LOCK_SHA" ]]; then
  log "installing frontend dependencies"
  ( cd "$FE" && npm ci --no-audit --no-fund ) && echo "$LOCK_SHA" > "$FE/node_modules/.lock-sha"
fi
if [[ "$(cat "$FE/dist/.built-from" 2>/dev/null)" != "$SHA" ]]; then
  log "building frontend for ${SHA:0:7}"
  if ( cd "$FE" && VITE_API_BASE="" npm run build ); then
    echo "$SHA" > "$FE/dist/.built-from"
  elif [[ -d "$FE/dist" ]]; then
    log "WARNING: frontend build failed; serving the previous build"
  else
    log "ERROR: frontend build failed and no previous build exists"; exit 1
  fi
fi

# The account mode (ALPACA_ACCOUNT_MODE in the LaunchAgent plist; unset = paper) picks
# the database: paper trading.db (unchanged), live a separate trading-live.db. A live
# process never opens the paper database (the app's mode stamp checks it too).
MODE="${ALPACA_ACCOUNT_MODE:-paper}"
case "$MODE" in
  paper) DB_FILE="$REPO/backend/trading.db" ;;
  live)  DB_FILE="$REPO/backend/trading-live.db" ;;
  *) log "ERROR: ALPACA_ACCOUNT_MODE must be paper or live (got '$MODE'); not starting"; exit 1 ;;
esac
log "account mode: $MODE (database $(basename "$DB_FILE"))"
export DATABASE_URL="sqlite+aiosqlite:///$DB_FILE"
# ADR-0008: only the live launcher sets this; it lets this process save settings (and,
# from phase 2b, trade on trading.db). Never set it in run_web.sh, previews or tests.
export TS_LIVE_SERVICE=1
export HISTORY_CACHE_DIR="$REPO/backend/data_cache"
exec /bin/bash "$LIVE/scripts/run_web.sh"
