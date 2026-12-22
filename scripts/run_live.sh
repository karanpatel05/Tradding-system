#!/usr/bin/env bash
# LaunchAgent entry point: ALWAYS serve the `main` branch, whatever branch the dev
# checkout happens to be on.
#
# Keeps a dedicated, service-owned git worktree (detached at `main`) next to the repo,
# pulls the latest `main` from GitHub (origin) on every (re)start, rebuilds the UI when
# the commit changed, and runs it against the repo's real data: backend/.env (symlinked,
# so API-tab writes still land in the repo's file), trading.db, data_cache and the
# session store. If GitHub can't be reached it serves the last fetched origin/main.
# Restart the agent after merging on GitHub to pick it up:
#   launchctl kickstart -k gui/$(id -u)/com.tradingsystem.web
#
# Installed (copied outside the repo) by scripts/install_autostart.sh, so it works no
# matter which branch the repo is on. Env: TS_REPO (required), TS_LIVE, TS_BRANCH,
# RUN_WEB_HOST, RUN_WEB_OPEN, ALPACA_ACCOUNT_MODE (paper | live; unset = paper).
#
# The live worktree is NOT for editing: local changes there are discarded on start.
set -euo pipefail

REPO="${TS_REPO:?TS_REPO must point at the repo checkout}"
LIVE="${TS_LIVE:-$REPO-live}"
BRANCH="${TS_BRANCH:-main}"
log() { echo "[run_live $(date '+%F %T')] $*"; }

# Pull the latest $BRANCH from GitHub. Never prompt, and give up on a stalled transfer,
# so a login with no network still boots (on the last fetched origin/$BRANCH).
if GIT_TERMINAL_PROMPT=0 GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=20 \
    git -C "$REPO" fetch --quiet origin "$BRANCH"; then
  log "fetched origin/$BRANCH @ $(git -C "$REPO" rev-parse --short "origin/$BRANCH")"
  # Keep the local $BRANCH in step too, fast-forward only (skipped if it has diverged
  # or is checked out somewhere; the server does not depend on it).
  git -C "$REPO" fetch --quiet origin "$BRANCH:$BRANCH" 2>/dev/null \
    || log "local $BRANCH not fast-forwarded (diverged or checked out); serving origin/$BRANCH"
else
  log "WARNING: could not fetch from GitHub; serving the last fetched origin/$BRANCH"
fi
TARGET="origin/$BRANCH"
git -C "$REPO" rev-parse --verify --quiet "$TARGET^{commit}" >/dev/null || TARGET="$BRANCH"

if [[ ! -e "$LIVE/.git" ]]; then
  log "creating live worktree $LIVE (detached at $TARGET)"
  git -C "$REPO" worktree add --detach "$LIVE" "$TARGET"
fi

# Pin to $TARGET. --force: this tree is service-owned.
git -C "$LIVE" checkout --quiet --force --detach "$TARGET"
git -C "$LIVE" clean -fdq          # untracked, non-ignored leftovers only
SHA="$(git -C "$LIVE" rev-parse HEAD)"
log "serving $TARGET @ ${SHA:0:7}"

# Shared, git-ignored runtime pieces live in the repo.
ln -sfn "$REPO/backend/.env" "$LIVE/backend/.env"
# Live mode's keys: a file the user creates by hand (0600). Linked only when it exists;
# the app also finds it through TS_REPO. Never read or printed here.
if [[ -e "$REPO/backend/.env.live" ]]; then
  ln -sfn "$REPO/backend/.env.live" "$LIVE/backend/.env.live"
else
  rm -f "$LIVE/backend/.env.live"
fi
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
