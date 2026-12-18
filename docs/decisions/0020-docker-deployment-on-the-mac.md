# ADR-0020: Run the live trader as the Docker Compose stack, first on this Mac, later in the cloud

Status: **Proposed** (plan only; nothing is built, stopped or migrated). · Date: 2026-12-15 ·
Source: the user's request, relayed by the PM: "turn off live app and switch to docker based
deployment on this mac so i can understand how cloud server works, and whenever i want to
switch to actual cloud, easily switch by turning off docker here and turning on there." ·
Authors: ARCHITECT, with SYSTEM MAINTAINENCE (the parked VPS plan) and BACKEND. · Runbook
draft: [`docs/process/docker-cutover-runbook.md`](../process/docker-cutover-runbook.md).

## Context

Today the live trader is the `com.tradingsystem.web` LaunchAgent: `scripts/run_live.sh`
fetches `origin/main` into a service-owned worktree, builds the UI and runs uvicorn on
SQLite (`backend/trading.db`). A second LaunchAgent, `com.tradingsystem.backtest-refresh`,
runs `deploy/backtest-refresher.sh`. The repository already ships the cloud shape:
`docker-compose.yml` (postgres + backend with `TS_LIVE_SERVICE=1` + refresher + caddy) and
`docs/cloud-deployment.md`. It has never run as the live trader.

The user wants the Mac to run exactly what a cloud server would run, so that moving to the
cloud later is "stop it here, start it there".

## Decision (proposed)

### 1. Target

The shipped compose stack, unchanged in shape, runs on this Mac as the **only** live
trader, replacing both LaunchAgents:

| Today (Mac) | Proposed (Mac Docker, later cloud) |
| --- | --- |
| `com.tradingsystem.web` (run_live.sh, uvicorn, SQLite) | `backend` container, `TS_LIVE_SERVICE=1`, Postgres |
| `com.tradingsystem.backtest-refresh` | `refresher` container (same loop, `nice -n 15`, `cpus: 0.5`) |
| tokenless LAN on :8765 with the Host allowlist (ADR-0001), plus `com.tradingsystem.wifi` (httpd on :8080 → :8765) | `caddy` on 443 (TLS + Basic Auth), reached over Tailscale and the LAN name (D7) |
| `trading.db` + `.trader.lock` flock | `postgres` volume + a Postgres advisory lock (new) |
| `~/Library/Logs/...` | `docker compose logs` (json-file, 5 × 10 MB per service) |

One `docker-compose.override.yml` per host carries the host-only parts (restart policy,
site address, Caddyfile copy). The Mac and the cloud differ only in that file and in
`.env`.

### 2. Postgres now, not SQLite in a volume (recommended)

**Recommendation: go to Postgres in this first step**, behind the gates below.

- **It is the point of the exercise.** The cloud stack is Postgres; running SQLite in
  Docker on the Mac would teach the container part but leave the database move, the
  riskiest part, for the cloud day. With Postgres now, the later move is `pg_dump` /
  `pg_restore` plus an rsync, which can be rehearsed.
- **SQLite in a bind-mounted volume is not safe here.** On Docker Desktop the file sits on
  a host share inside a Linux VM. SQLite's locking and the app's `fcntl.flock` trader lock
  are not reliable across that boundary, so a host process and a container could both
  believe they own `trading.db`. A named volume avoids that but still needs a new lock for
  the cloud day.
- **The cost:** the live code paths have only ever run on SQLite. The CI and every test
  run use SQLite. Postgres differences the code already knows about (naive datetimes,
  integer→boolean, upserts in `minute_store`) are handled, but nothing proves the whole
  suite passes on Postgres. That is gate G1 below.

If the gates can't be met in reasonable time, the fallback is SQLite in a **named** Docker
volume (not a bind mount), with the flock lock, and Postgres on the cloud day. The user
decides (open decision D1).

### 3. Pre-work, each its own PR, reviewed before any cutover

- **G1. Postgres readiness** (BACKEND, QA). Read from main and a read-only copy of the live
  `trading.db`:
  - **A real blocker:** `xsp_fly_sessions.mode` is `String(8)`, but every XSP row stores
    `"alpaca_paper"` (12 characters). SQLite ignores VARCHAR lengths; Postgres enforces
    them, so both the migration of the 12 existing rows and **every new XSP session
    insert** would fail: XSP couldn't trade on Postgres. Fix: `String(16)`, plus a test
    that pins model lengths against the values the code writes.
  - **Measured clean:** every other String column fits its limit; Booleans are all 0/1;
    every `DateTime` column is `timezone=True`; there are no foreign keys; no LIKE,
    `group_by`, `distinct` or JSON-in-WHERE queries.
  - **Datetimes:** rows are stored as naive UTC text, and both stores' `_aware()` attach UTC
    on read (a no-op on Postgres, where asyncpg returns aware UTC). Still to verify: any
    write of a naive datetime into a timestamptz column through asyncpg, and every
    `datetime.combine(...)` without a tz.
  - **NULL ordering** differs (Postgres puts NULLs last on ASC and first on DESC). Check
    `routers/strategies.py`'s `entry_time desc` on a nullable column.
  - **Concurrency:** SQLite serializes writers and Postgres doesn't. Idempotency relies on
    unique-constraint `IntegrityError`s (sessions, fund snapshot), which behave the same,
    but races SQLite masked can surface. Add concurrent-insert tests for both paths.
  - **The suite doesn't exercise Postgres as it stands:** 55 of 176 test files create their
    own `sqlite+aiosqlite` engines. They need a shared engine fixture keyed off
    `DATABASE_URL`, plus a Postgres 16 service in CI.
  - **Rough size:** about 1 day for the code fixes and audit, 1–2 days for the fixtures and
    a full CI run on Postgres, plus whatever that run turns up.
- **G2. SQLite → Postgres migration tool** (BACKEND):
  - **Source:** a `sqlite3 .backup` of `trading.db` taken with the service stopped; the
    script refuses the real `trading.db` path and a non-empty target.
  - **Schema** from the current models (after the `mode` fix), not by replaying
    `_ensure_added_columns`. Table order is free (no foreign keys).
  - **Copy rules:**
    - keep ids, then `setval(pg_get_serial_sequence(t, 'id'), max(id))` for every
      integer-id table;
    - `market_bars_1m` (~91k rows, composite key) in batches;
    - JSON columns (`legs`, `fills`, `data`, `reconciliation`, `allocations`, `fee_ids`,
      `tc_tickers`) parsed and inserted as JSON, failing on any parse error;
    - datetimes parsed and given UTC; 0/1 to bool;
    - **fail loudly on any over-length string; never truncate.**
  - **Verification report, per table:** the row count, a checksum of canonicalized rows
    (datetimes as UTC ISO, floats as repr, JSON with sorted keys), and `max(id)` against
    the sequence.
  - **App-level equality** before and after, all from the database only: each strategy's
    `/api/strategies/{key}/pnl`, the journal calendar, `strategy_fee_actuals`, fund
    snapshots, open sessions and statuses, and the ledger's net positions.
- **G3. Postgres single-trader lock** (BACKEND, ADR-0005 amendment). Today
  `trader_lock.py` skips the lock for any non-SQLite database. The proposal:
  - `pg_try_advisory_lock(<fixed key>)` on **one dedicated asyncpg connection** held for
    the process lifetime, **never from the pool** (a pooled connection is reused, and the
    lock goes with it);
  - liveness: a 5 s `SELECT 1` heartbeat, TCP keepalives, and `idle_session_timeout = 0` /
    `idle_in_transaction_session_timeout = 0` for that role;
  - if the connection drops, Postgres has already released the lock, so the process must
    at once become an observer (`trader_lock.is_observer()`, which already makes
    `trading_base()` refuse every write), stop its workers and alert. It **never
    re-acquires silently**; only a restart does;
  - the same observer behaviour as the flock: no workers, no orders, no mutating requests,
    `/health` `trader: false`.

  Like the flock, the lock is **per database**. It can't stop the old LaunchAgent (on
  SQLite) and the container (on Postgres) from both trading the account, nor a Mac and a
  cloud server each with their own Postgres. Only the runbook's disable-and-retire step,
  its post-restart checks and the strict "one stack running" rule (section 5) cover those
  cases.
- **G4. Mac-only assumptions** (BACKEND, SM, QQQ LIVE), each resolved or accepted:
  - `run_live.sh`'s fetch of `origin/main` on every start: replaced by an explicit
    `git pull` + `docker compose up -d --build` after hours (section 4).
  - `HISTORY_CACHE_DIR` and `backend/data_cache`: already mounted into both containers;
    keep `qqq_credit_spread/.fees-finra-taf` and `xsp_full_bt/` with it.
  - **The `com.karan.spreadlive` guard** (`QqqSpreadStrategy._daemon_running`) reads the
    daemon's lock file under `~/live_system_maintenance/live/state` and probes its pid. In
    a container the folder isn't there and host pids aren't visible, so the guard always
    reads "not running". The daemon has been stopped by the user since 2026-12-03 and must
    never run again, so the proposal is to accept this and record it (D4; BACKEND
    agrees). Before the cutover, SM checks on the host that the daemon is unloaded and
    disabled, and that nothing else holds the Tastytrade login.
  - **Access:** `ALLOWED_HOSTS` and `SITE_ADDRESS` must carry the Mac's Tailscale name
    (and `backend` for the refresher). Caddy's `tls internal` issues a self-signed cert;
    the browser must trust Caddy's root once, or Tailscale's own HTTPS cert is used (D3).
  - **Basic Auth:** the stack puts a password in front of the app. Today's LAN access is
    deliberately tokenless (ADR-0001). The user decides whether the Mac stack keeps Basic
    Auth (as the cloud must) or runs Caddy without it, reachable only over Tailscale (D2).
  - **Logs and journal:** the app's journal is in the database and moves with it. Process
    logs move from `~/Library/Logs/trading-system.*.log` to `docker compose logs`; the
    ORDER_LATENCY and stream lines TRADING MONITOR reads come from there.
  - **Settings writes:** `backend/.env` is mounted read-write into the backend only
    (ADR-0008 unchanged: the live service is the only writer).
  - **Tastytrade session:** one session per process (ADR-0009); the refresher reads XSP
    bars from the backend over the compose network and never opens its own.
  - **Time zone:** the backend computes ET itself; the refresher sets `TZ=America/New_York`.
  - **Python:** the image is `python:3.14-slim`; the Mac venv is 3.14.2. Pin the image to a
    patch version in G1 so tests and live match.
  - **The LAN proxy `com.tradingsystem.wifi`** (`/usr/sbin/httpd`, "Local WiFi/httpd.conf",
    :8080, `karans-mac-mini.local`, ProxyPass to :8765 with websocket upgrade) breaks when
    :8765 goes away. Retire it, or repoint it at Caddy (D7). Every entry point name (the
    Tailscale name, `karans-mac-mini.local`, the LAN IP) must be in `SITE_ADDRESS`,
    `ALLOWED_HOSTS` and Caddy's site list.
  - **Settings writes into a bind-mounted single file** rely on ADR-0008's EBUSY/EXDEV
    in-place fallback; the rehearsal saves a harmless setting and checks it persisted and
    the file stayed 0600.
- **G5. The served commit** (BACKEND, SM): `run_live.sh`'s "serving origin/main @ <sha>"
  line goes away. A `GIT_SHA` build arg becomes an env var and a `/health` field, and
  images are tagged by commit (`tradingsystem-backend:${GIT_SHA}`, the refresher on the
  same tag), so a bad release rolls back with `--no-build`. The last ~5 tags are kept.

### 4. Updates and restarts under Docker

- **Update** (SYSTEM MAINTAINENCE, after 17:05 ET, never 09:30–16:00): `git pull` on a
  clean deploy checkout of `main`, then `GIT_SHA=<sha> docker compose up -d --build`. Builds happen on
  the Mac's CPU; on 1-vCPU cloud hosts, build off-box and pull the image.
- **Restart only the app:** `docker compose up -d --no-deps --force-recreate backend`.
- **Rollback of a bad release:** `GIT_SHA=<previous> docker compose up -d --no-build`, from
  the kept image tags (G5).
- **Roles:** VERSION CONTROL is unchanged (merges on the user's OK). SM's restart
  checklist swaps `launchctl kickstart` for the compose commands and checks
  `docker compose ps`, `/health` (trader, settings_writable) and the served commit.
  TRADING MONITOR reads logs with `docker compose logs backend` and the database with
  `docker compose exec postgres psql` (read-only role, created in G2).

### 5. The later Mac → cloud move

Same compose file; only the override and `.env` change.

1. After hours, with the user's OK: `docker compose stop` on the Mac **and** confirm it is
   stopped (no `backend` container running, `/health` unreachable).
2. `pg_dump -Fc` from the Mac's Postgres, `pg_restore` into the cloud Postgres; rsync
   `backend/data_cache/` and copy both `.env` files (0600).
3. `docker compose up -d` in the cloud; the same checks as the Mac cutover.
4. Point the dashboard: Tailscale on the server (simplest) or a DNS A record with Caddy's
   Let's Encrypt cert (drop `tls internal`).
5. **Strict rule: never both stacks running.** The advisory lock can't see across two
   databases. The Mac stack is stopped and its restart policy disabled before the cloud
   one starts; SM confirms both sides.
6. **Rollback to the Mac:** stop the cloud stack, dump its Postgres back, restore on the
   Mac, start the Mac stack. Rehearsed once before the real move.

### 6. Mac resources, sleep and logs

- **Docker Desktop** runs a Linux VM: about 2 GB of its cap is its own reserve, plus the
  containers. Measured on the Mac on 12-08 (bare metal; Docker isn't installed yet):
  - the backend: 78–84 MB RSS at ~2–6% of one M1 core;
  - a vite build: ~390 MB peak, 2.4 s idle, but 1–3 min under the PaperTack-simulator load
    (load average 137–525);
  - an XSP variant: ~270 MB and 3 s (a full rebuild ~18 s);
  - data_cache ~142 MB, trading.db ~6 MB, logs ~5 MB/day.

  PaperNest keeps priority (team rule): cap the VM at 4 GB and 2 CPUs, build only after
  hours, and report the measured impact; never pause PaperNest. Bare metal has already
  shown 35–40 s stale-data blips during simulator spikes, and a CPU-capped VM may see
  more, so the rehearsal records `docker stats` during a build and an XSP rebuild.
- **Sleep and reboot:** as today, a sleeping Mac stops trading, and Docker Desktop's VM
  pauses with it. `pmset` shows `autorestart 1` and `sleep 1`, and nothing of ours keeps
  the Mac awake today. So:
  - add a market-day keep-awake (`caffeinate -s` as a LaunchAgent, or `pmset` `sleep 0` on
    AC);
  - set Docker Desktop to start at login, as a checked precondition;
  - run the services with `restart: unless-stopped`.

  After a reboot, startup recovery and the wait-resume rules (ADR-0017) apply as now.
- **The old LaunchAgents must not come back.** `launchctl bootout` lasts only until the
  next login, and both plists have RunAtLoad (web also KeepAlive). The Mac auto-rebooted
  on 12-10 at 21:19 ET; such a reboot would start the old web agent, which trades on
  SQLite while Docker trades on Postgres: two traders the advisory lock can't see. The
  cutover therefore disables them (`launchctl disable`) and moves the plists to
  `retired-launchagents/`, and every restart check confirms they stay gone.
- **Logs:** at ~5 MB/day the 5 × 10 MB cap holds only ~10 days of the backend, and
  TRADING MONITOR and the stream reviews need weeks. Recommended: a nightly
  `docker compose logs --since 24h backend` to `~/Library/Logs/trading-system/`, gzipped
  after 7 days and kept 90 (D5); or raise the backend to 10 × 20 MB.

## Risks

1. **First live run on Postgres.** Mitigated by G1 (full suite on Postgres), G2
   (verified migration, rehearsed) and a rehearsal stack with routing off before cutover.
2. **Two traders across machines** at the cloud move. Mitigated only by the strict stop
   rule and checks; the advisory lock covers one database only.
3. **Migration mismatch** (missing rows, P&L drift, ledger differences): the G2 report must
   be clean before cutover; SQLite stays untouched for rollback.
4. **Docker Desktop on macOS** (updates, VM restarts, licence terms for personal use):
   Docker Desktop updates are applied only after hours.
5. **The old LaunchAgents returning after a reboot** (two traders on two databases):
   disabled and retired at cutover, checked after every restart.
6. **R1 depends on `main` still running on SQLite** while the agents can be restored.
   Docker-era PRs (the advisory lock, GIT_SHA) must keep SQLite working until the retired
   plists are deleted.
7. **Self-signed TLS and Basic Auth** change how the user opens the dashboard.
8. **The spreadlive guard** can't work inside a container (D4).
9. **Rollback window:** after the first day of trading on Postgres, rolling back to SQLite
   loses that day's records unless they are copied back; the rollback is clean only
   before the first trade.

## Open decisions for the user (via the PM)

- **D1.** Postgres now (recommended) or SQLite in a named volume first.
- **D2.** Basic Auth on the Mac stack, or Caddy without a password, reachable only over
  Tailscale.
- **D3.** TLS on the Mac: Caddy's internal CA (trust its root once) or Tailscale HTTPS.
- **D4.** Accept that the spreadlive guard is inert in Docker (the daemon stays stopped).
- **D5.** Log retention: the 50 MB cap per service, or nightly copies.
- **D6.** Cutover date: 17:30 ET or later (after the 17:15 XSP publish), and not the
  evening before a half day such as 12-23.
- **D7.** The LAN proxy `com.tradingsystem.wifi`: retire it, or repoint it at Caddy.

## Estimated sequence of PRs

1. BACKEND: the `mode` column fix, the Postgres audit items, a shared engine fixture and a
   Postgres CI job, then the fixes the full suite on Postgres turns up (G1).
2. BACKEND: Postgres advisory trader lock + tests (G3), with an ADR-0005 amendment.
3. BACKEND: the SQLite → Postgres migration script, verification report and a read-only
   DB role (G2).
4. BACKEND + SM: `GIT_SHA` in `/health` and images tagged by commit (G5).
5. SM: the Mac compose override and `.env` template, Docker Desktop settings, the
   keep-awake, disabling and retiring both agents and the wifi proxy (D7) in
   install/uninstall, nightly logs and `pg_dump`, and the restart checklist rewritten for
   compose (G4).
6. ARCHITECT: this ADR to Accepted, the runbook final, README "Run as a service" and the
   overview's deployment section.
7. SM: the rehearsal on copies (routing off), then the cutover, each step on the user's
   OK.

## Where in the code

`docker-compose.yml`, `deploy/Caddyfile`, `deploy/backtest-refresher.sh`,
`backend/Dockerfile`, `backend/app/engine/trader_lock.py` (G3), a new migration script under
`backend/scripts/` (G2), `scripts/run_live.sh` and `scripts/install_autostart.sh` (retired
or kept for rollback), `backend/app/strategies/qqq_credit_spread/strategy.py` (the
spreadlive guard, D4).
