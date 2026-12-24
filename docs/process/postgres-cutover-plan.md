# Postgres cutover plan (ADR-0026)

The design is in ADR-0026. Each step is a PR, merged by VERSION CONTROL on the user's OK.
Every restart is done by SYSTEM MAINTAINENCE, never from 09:30 to 16:00 ET. Nothing here
touches `com.karan.spreadlive`. No session reads the live keys or the database password
files.

## Before the cutover (PRs, in order)

1. **Postgres readiness** (BACKEND, QA):
   - the length audit on read-only copies, and `xsp_fly_sessions.mode` widened to
     `String(16)`;
   - the length-pinning test;
   - the datetime, NULL-order and concurrency fixes;
   - the shared engine fixture and the test guard for the production database names;
   - the full suite green on a local scratch Postgres;
   - the CI Postgres job, once the user has run `gh auth refresh -s workflow`.
2. **The advisory lock** (BACKEND): ADR-0005 amended, the lock-loss policy (D3), and a live
   startup refusal on Postgres without the lock.
3. **The migration tools** (BACKEND): forward and reverse, with the verification report.
4. **Ops** (SYSTEM MAINTAINENCE, BACKEND):
   - Homebrew Postgres pinned, on 127.0.0.1 and the socket only;
   - the roles and the 0600 password files;
   - the backend's password-file connection;
   - `run_live.sh` and `install_autostart.sh` given a Postgres branch;
   - the nightly `pg_dump` with one test restore;
   - TRADING MONITOR moved to `scripts.monitor_get`.

## Rehearsal (after hours, any day, no orders)

1. Check that Postgres is up, the roles exist and the password files are 0600.
2. Take a `sqlite3 .backup` of `trading-live.db` with the service running. It is only a
   copy, for the rehearsal.
3. Forward-migrate the copy into a scratch database (`trading_rehearsal`). The report
   must be clean, including the caps, the flags and the stamp.
4. Boot a second backend against `trading_rehearsal` with `--lifespan off`, no broker
   keys and order routing off. Compare the app-level endpoints with the live service's.
5. Reverse-migrate `trading_rehearsal` to a scratch SQLite file, and compare.
6. Drop the scratch databases. Write down the timings.

## Cutover (a non-trading day, the user's OK at each step)

1. **Flat:**
   - Kill reports `fully_flat`;
   - no `shares_open`;
   - empty `unsettled` and `close_unsettled`;
   - no working orders at Alpaca.
2. **Stop** `com.tradingsystem.web` and the backtest refresher. Confirm no backend process
   is running.
3. **Back up:** `sqlite3 .backup` of `trading-live.db` (and `trading.db` if D2 migrates
   it). Keep the originals untouched; they are the rollback.
4. **Migrate** into `trading_live` (and `trading_paper_archive`). The report must be
   clean, or stop and roll back.
5. **Point the service at Postgres:** a passwordless `DATABASE_URL` plus the password
   file. Start it.
6. **Check:**
   - `/health` `trader: true`;
   - `GET /api/system/status` shows `mode: live` and the lock held (the monitor token);
   - the stamp and the account pin are accepted;
   - the caps match the report;
   - the active flags match;
   - the chart history is present;
   - Kill reports `fully_flat`;
   - log in again (the sessions were not copied).
7. **Take the first `pg_dump`.**
8. **The next session:** TRADING MONITOR watches both entries and the closes.

## Rollback

- **Before the first live trade on Postgres:** stop the service, point `DATABASE_URL` back
  at `trading-live.db`, and start it.
- **After it (within 10 trading days, only when flat):** stop, reverse-migrate
  `trading_live` into a new SQLite file, verify it, point the service at it, and start.
- **After the window:** SQLite is retired from the live path, and Postgres restores come
  from `pg_dump`.
