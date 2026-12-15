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
| tokenless LAN on :8765 with the Host allowlist (ADR-0001) | `caddy` on 443 (TLS + Basic Auth), reached over Tailscale |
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

- **G1. Postgres test run** (BACKEND, QA): the full backend suite passes against
  Postgres 16 in a throwaway container, outside market hours; a CI job for it.
- **G2. SQLite → Postgres migration tool** (BACKEND): a script that copies every table
  from a **copy** of `trading.db` into Postgres, in dependency order, preserving ids and
  resetting sequences. It verifies, table by table: row counts; per-strategy realized P&L
  totals, fee totals and open `TradeRecord`s; the app ledger's net positions per symbol
  (`app_net_positions()`); the latest session row per strategy; settings and halt flags.
  It refuses to run against the real `trading.db` path or a non-empty target, and writes
  a report. Rehearsed on copies until the report is clean.
- **G3. Postgres single-trader lock** (BACKEND, ADR-0005 amendment): today
  `trader_lock.py` skips the lock for any non-SQLite database. Add a session-level
  `pg_try_advisory_lock` on a fixed key, held on one dedicated connection for the process
  lifetime, with the same observer behaviour as the flock (no workers, no orders, no
  mutating requests, `/health` `trader: false`). The connection dropping must turn the
  process into an observer, never leave two traders. This makes two backends on one
  database impossible. It does **not** span two databases: the Mac and a cloud server
  each with their own Postgres would both trade. That case is covered only by the strict
  "one stack running" rule (section 5) and its checks.
- **G4. Mac-only assumptions** (BACKEND, SM, QQQ LIVE), each resolved or accepted:
  - `run_live.sh`'s fetch of `origin/main` on every start: replaced by an explicit
    `git pull` + `docker compose up -d --build` after hours (section 4).
  - `HISTORY_CACHE_DIR` and `backend/data_cache`: already mounted into both containers;
    keep `qqq_credit_spread/.fees-finra-taf` and `xsp_full_bt/` with it.
  - **The `com.karan.spreadlive` guard** (`QqqSpreadStrategy._daemon_running`) reads the
    daemon's lock file under `~/live_system_maintenance/live/state` and probes its pid. In
    a container the folder isn't there and host pids aren't visible, so the guard always
    reads "not running". The daemon has been stopped by the user since 2026-12-03 and must
    never run again, so the proposal is to accept this and record it (D4), with SM's
    after-hours check that the daemon stays unloaded.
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

### 4. Updates and restarts under Docker

- **Update** (SYSTEM MAINTAINENCE, after 17:05 ET, never 09:30–16:00): `git pull` on a
  clean deploy checkout of `main`, then `docker compose up -d --build`. Builds happen on
  the Mac's CPU; on 1-vCPU cloud hosts, build off-box and pull the image.
- **Restart only the app:** `docker compose up -d --no-deps --force-recreate backend`.
- **Rollback of a bad release:** check out the previous `main` commit and rebuild; images
  are tagged with the commit so a known-good one can be started without a build.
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

- **Docker Desktop** runs a Linux VM: about 2 GB RAM reserved plus the containers (the
  backend ~80 MB RSS, Postgres ~100–200 MB). Builds take 0.7–1.2 GB for a few minutes.
  PaperNest keeps priority (team rule): cap the VM at 4 GB and 2 CPUs in Docker Desktop
  settings, build only after hours, and report the measured impact, never pause PaperNest.
- **Sleep and reboot:** as today, a sleeping Mac stops trading. Docker Desktop must start
  at login, and the services use `restart: unless-stopped`. Keep the existing keep-awake
  settings for market hours. After a reboot, startup recovery and the wait-resume rules
  (ADR-0017) apply as they do now.
- **Logs:** capped at 5 × 10 MB per service. For longer history, SM copies them nightly
  or raises the cap (D5).

## Risks

1. **First live run on Postgres.** Mitigated by G1 (full suite on Postgres), G2
   (verified migration, rehearsed) and a rehearsal stack with routing off before cutover.
2. **Two traders across machines** at the cloud move. Mitigated only by the strict stop
   rule and checks; the advisory lock covers one database only.
3. **Migration mismatch** (missing rows, P&L drift, ledger differences): the G2 report must
   be clean before cutover; SQLite stays untouched for rollback.
4. **Docker Desktop on macOS** (updates, VM restarts, licence terms for personal use):
   Docker Desktop updates are applied only after hours.
5. **Self-signed TLS and Basic Auth** change how the user opens the dashboard.
6. **The spreadlive guard** can't work inside a container (D4).
7. **Rollback window:** after the first day of trading on Postgres, rolling back to SQLite
   loses that day's records unless they are copied back; the rollback is clean only
   before the first trade.

## Open decisions for the user (via the PM)

- **D1.** Postgres now (recommended) or SQLite in a named volume first.
- **D2.** Basic Auth on the Mac stack, or Caddy without a password, reachable only over
  Tailscale.
- **D3.** TLS on the Mac: Caddy's internal CA (trust its root once) or Tailscale HTTPS.
- **D4.** Accept that the spreadlive guard is inert in Docker (the daemon stays stopped).
- **D5.** Log retention: the 50 MB cap per service, or nightly copies.
- **D6.** Cutover date (after hours, not the evening before a half day such as 12-23).

## Estimated sequence of PRs

1. BACKEND: Postgres CI job and fixes found by the full suite on Postgres (G1).
2. BACKEND: Postgres advisory trader lock + tests (G3), with an ADR-0005 amendment.
3. BACKEND: the SQLite → Postgres migration script, verification report and a read-only
   DB role (G2).
4. SM: compose override for the Mac, `.env` template, Docker Desktop settings, the
   restart checklist; `install_autostart.sh` gains an uninstall path for both agents (G4).
5. ARCHITECT: this ADR to Accepted, the runbook final, README "Run as a service" and the
   overview's deployment section.
6. SM: rehearsal on copies (routing off), then the cutover, each step on the user's OK.

## Where in the code

`docker-compose.yml`, `deploy/Caddyfile`, `deploy/backtest-refresher.sh`,
`backend/Dockerfile`, `backend/app/engine/trader_lock.py` (G3), a new migration script under
`backend/scripts/` (G2), `scripts/run_live.sh` and `scripts/install_autostart.sh` (retired
or kept for rollback), `backend/app/strategies/qqq_credit_spread/strategy.py` (the
spreadlive guard, D4).
