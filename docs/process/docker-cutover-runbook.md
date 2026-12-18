# Runbook (DRAFT): move the live trader from the LaunchAgents to Docker on this Mac

Status: **draft for review; not approved, nothing run.** Design: [ADR-0020](../decisions/0020-docker-deployment-on-the-mac.md).
Owner: SYSTEM MAINTAINENCE runs it; ARCHITECT keeps it current. Every step marked **[OK]**
waits for the user's explicit OK, relayed by the PM.

## Preconditions (all must be true)

- [ ] The ADR-0020 pre-work is merged and reviewed:
  - the Postgres suite (G1);
  - the migration tool, with a clean rehearsal report (G2);
  - the Postgres advisory lock (G3);
  - the Mac assumptions, resolved or accepted (G4);
  - the commit in `/health` and images tagged by commit (G5).
- [ ] Open decisions D1–D7 are answered.
- [ ] A **rehearsal** has been run in two stages, after hours (BACKEND's design):
  - **(a) Offline**, to prove boot, schema and endpoints:
    - a migrated copy, on a separate port and volume;
    - blank Alpaca keys **and** blank Tastytrade credentials;
    - `ENABLE_LIVE_ORDERS=false` and `TRADE_STREAM_SHADOW=false`;
    - every strategy set idle in the copy.

    `ENABLE_LIVE_ORDERS=false` alone isn't enough, because it simulates fills into the
    database. Blank Alpaca keys alone aren't either: Tastytrade would open a second
    DXLink session, and its limit is unverified.
  - **(b) Read-only against real Alpaca:** the same copy started **as an observer**, with
    the G3 advisory lock held from a separate psql session. The workers are off, and
    every write and order is refused (the flock observer's code path). Real Alpaca reads
    (the ledger, recovery, `/health`) can then be checked with no order path open.
    Tastytrade stays blank and `TRADE_STREAM_SHADOW=false`.
- [ ] The rehearsal also showed:
  - the stack started from a migrated copy, and `/health` showed `trader: true` in (a);
  - the UI loaded through every chosen entry point (Tailscale, the LAN name, D7);
  - a harmless setting saved from the API tab persisted, and `backend/.env` stayed 0600;
  - `docker stats` recorded during an image build and an XSP rebuild;
  - `docker compose down` returned cleanly;
  - the rollback R1 was exercised once.
- [ ] Docker Desktop is installed, set to **start at login** (checked), and capped at
      4 GB / 2 CPU.
- [ ] A market-day keep-awake is in place: `caffeinate -s` as a LaunchAgent, or
      `pmset` `sleep 0` on AC. `autorestart` is already on.
- [ ] **Timing:** start at **17:30 ET or later**, after the 17:15 XSP backtest publish has
      logged "done", and not the evening before a half day (for example 12-23).
- [ ] **Both strategies flat:** no open legs, no working orders, and no `waiting` or
      `entering` session rows.
- [ ] `com.karan.spreadlive` is unloaded, and it stays that way (never start it).
- [ ] Until the LaunchAgents are deleted, `main` must still run on SQLite, so that R1
      (run_live.sh serving `origin/main`) works.

## Cutover

1. **Snapshot.** Record:
   - `/health` and the served commit (run_live's "serving origin/main @ <sha>" line);
   - `launchctl list | grep tradingsystem`;
   - the positions view and Alpaca's positions, both flat;
   - each strategy's status.
2. **Stop, disable and retire the agents** **[OK]**. For each of `com.tradingsystem.web`
   and `com.tradingsystem.backtest-refresh`:
   - `launchctl bootout gui/$(id -u)/<label>`;
   - `launchctl disable gui/$(id -u)/<label>`, which persists across reboots: both plists
     have RunAtLoad and the web agent has KeepAlive;
   - move the plist to `~/Library/Application Support/TradingSystem/retired-launchagents/`.

   Then:
   - handle `com.tradingsystem.wifi` (the LAN httpd proxy on :8080 → :8765) per D7:
     retire it the same way, or repoint it at Caddy;
   - confirm nothing listens on :8765 and no uvicorn or refresher process remains.
3. **Backup** **[OK]**, after the stop, so no after-hours write is missed (the fee
   reconciler, the 16:05 QQQ provisional booking, the refresher publishes):
   - `sqlite3 backend/trading.db ".backup backups/trading-<date>.db"`;
   - copy `backend/.env` and `backend/data_cache/` to the backup folder;
   - record checksums.
4. **Migrate** **[OK]**. Run the G2 script from the **backup copy** into the empty Postgres
   volume, with only `docker compose up -d postgres` running. Read the report: counts,
   P&L and fee totals, open records, the ledger's net positions, settings and halt flags
   must all match. Stop here on any mismatch (rollback R2).
5. **Start the stack** **[OK]**: `GIT_SHA=<main sha> docker compose up -d --build`. Wait for
   postgres to show healthy and for backend, refresher and caddy to be Up.
6. **Checks.** All must pass; any failure means rollback.
   - `/health` through Caddy shows `status: ok`, `broker: alpaca-paper`, `trader: true`,
     `settings_writable: true` and the expected `git_sha`.
   - The trader lock: `pg_locks` shows the advisory lock held by the backend's
     connection. Never start a second backend against the live database to test it; G3's
     tests and the rehearsal prove the observer behaviour.
   - Startup recovery is clean in the journal (no `reconciliation_failed`).
   - Positions are flat at Alpaca and in the app ledger, with no working tagged orders.
   - The `trade_updates` stream is connected (`/api/orders/latency`).
   - The fund snapshot is readable. Both strategies' settings match the snapshot (XSP and
     QQQ params, cutoffs, re-centering, stub gaps), and so does each strategy's status.
   - The refresher log shows both jobs scheduled.
   - The UI works through every chosen entry point from the user's devices: Overview,
     Strategies, and the Journal history (December calendar intact).
   - `launchctl list | grep tradingsystem` shows no web or backtest job.
7. **Hand-over.** SM reports to the PM. TRADING MONITOR watches the next session's 09:30
   snapshot, the 09:45 XSP entry and the 10:30 QQQ entry in `docker compose logs`.

## After any Mac restart (standing check)

- `launchctl list | grep tradingsystem` shows no web or backtest job.
- `docker compose ps` shows exactly one backend, Up.
- `/health` shows `trader: true` and the expected `git_sha`.

## Rollback (fast; rehearsed once before the cutover)

- **R1, before the first trade on Postgres:**
  1. `docker compose down`, keeping the volume for diagnosis;
  2. move the plists back to `~/Library/LaunchAgents/`;
  3. `launchctl enable`, then `launchctl bootstrap` each agent (and the wifi proxy, if it
     was retired);
  4. confirm `/health` on :8765.

  The stack never wrote SQLite, so nothing is lost.
- **R2, a migration mismatch at step 4:** stop Postgres, then restore the agents as in R1.
- **R3, after trading on Postgres:**
  1. stop the stack after hours;
  2. export that period's sessions and journal from Postgres for the record;
  3. then R1.

  Those days' records exist only in Postgres unless they are copied back; the user
  decides that at the time.
- **A bad release under Docker (not a full rollback):**
  `GIT_SHA=<previous> docker compose up -d --no-build`. The last ~5 image tags are kept.

## After the cutover

- **Updates:** `git pull`, then `GIT_SHA=$(git rev-parse --short HEAD) docker compose up -d
  --build`, after 17:05 ET only.
- **Backups:** a nightly `pg_dump -Fc` to the backup folder, kept 14 days (SM).
- **Logs:** a nightly `docker compose logs --since 24h backend` to
  `~/Library/Logs/trading-system/YYYY-MM-DD.log`, gzipped after 7 days and kept 90 (D5).
- **The retired plists** stay in `retired-launchagents/` for 2 weeks after a clean run,
  then are deleted. From then on, `main` no longer has to run on SQLite.
