# Runbook (DRAFT): move the live trader from the LaunchAgents to Docker on this Mac

Status: **draft for review; not approved, nothing run.** Design: [ADR-0020](../decisions/0020-docker-deployment-on-the-mac.md).
Owner: SYSTEM MAINTAINENCE runs it; ARCHITECT keeps it current. Every step marked **[OK]**
waits for the user's explicit OK, relayed by the PM.

## Preconditions (all must be true)

- [ ] The ADR-0020 pre-work is merged and reviewed: Postgres suite (G1), migration tool
      with a clean rehearsal report (G2), Postgres advisory lock (G3), Mac assumptions
      resolved or accepted (G4). Open decisions D1–D6 answered.
- [ ] A **rehearsal** has been run on copies with routing off: the stack started from a
      migrated copy, `/health` showed `trader: true`, the UI loaded over Tailscale, and
      `docker compose down` returned cleanly.
- [ ] Docker Desktop is installed, starts at login, and is capped (D-settings: 4 GB, 2 CPU).
- [ ] After 17:05 ET, on a day whose next session is not a half day eve; both strategies
      flat (no open legs, no working orders, no `waiting` or `entering` session rows).
- [ ] `com.karan.spreadlive` is unloaded and stays so (never start it).

## Cutover

1. **Snapshot.** Record `/health`, the served commit, `launchctl list | grep tradingsystem`,
   the positions view and Alpaca's positions (both flat), and each strategy's status.
2. **Backup** **[OK]**: stop nothing yet. `sqlite3 backend/trading.db ".backup
   backups/trading-<date>.db"`; copy `backend/.env` and `backend/data_cache/` to the
   backup folder. Record checksums.
3. **Stop and disable both LaunchAgents** **[OK]**:
   `launchctl bootout gui/$(id -u)/com.tradingsystem.web` and
   `.../com.tradingsystem.backtest-refresh`. Confirm nothing listens on :8765 and no
   uvicorn process remains. Keep the plists (rollback needs them).
4. **Migrate** **[OK]**: run the G2 script from the **backup copy** into the empty Postgres
   volume (`docker compose up -d postgres` only). Read the report: counts, P&L and fee
   totals, open records, ledger net positions, settings and halt flags all match. Stop
   here on any mismatch (rollback = step R2).
5. **Start the stack** **[OK]**: `docker compose up -d --build`. Wait for postgres healthy,
   backend and caddy Up.
6. **Checks** (all must pass; any failure → rollback):
   - `/health` through Caddy: `status: ok`, `broker: alpaca-paper`, `trader: true`,
     `settings_writable: true`, the expected commit;
   - the trader lock: `pg_locks` shows the advisory lock held by the backend's
     connection. Never start a second backend against the live database to test it; the
     observer behaviour is proven by G3's tests and the rehearsal;
   - startup recovery clean in the journal (no `reconciliation_failed`);
   - positions flat at Alpaca and in the app ledger; no working tagged orders;
   - the `trade_updates` stream connected (`/api/orders/latency`);
   - the fund snapshot readable; both strategies' settings as before (XSP and QQQ params,
     cutoffs, re-center, stub gaps), each strategy's status as before;
   - the refresher log shows both jobs scheduled;
   - the UI over Tailscale from the user's devices (Overview, Strategies, Journal history
     intact, including the December calendar).
7. **Hand-over**: SM reports to the PM; TRADING MONITOR watches the next session's 09:30
   snapshot, the 09:45 XSP entry and the 10:30 QQQ entry from `docker compose logs`.

## Rollback (fast, rehearsed once before the cutover)

- **R1, before the first trade on Postgres:** `docker compose down` (keep the volume for
  diagnosis), `launchctl bootstrap` both plists, confirm `/health` on :8765. SQLite was
  never written by the stack, so nothing is lost.
- **R2, migration mismatch at step 4:** stop Postgres, re-enable the LaunchAgents as R1.
- **R3, after trading on Postgres:** stop the stack after hours, export that period's
  sessions and journal from Postgres for the record, then R1. Those days' records exist
  only in Postgres unless copied back (a decision for the user at that time).

## After the cutover

- Updates: `git pull` + `docker compose up -d --build`, after 17:05 ET only.
- Backups: a nightly `pg_dump -Fc` to the backup folder, kept 14 days (SM).
- The LaunchAgent plists stay installed but unloaded for 2 weeks, then are removed.
