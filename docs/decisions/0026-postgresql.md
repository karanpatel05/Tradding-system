# ADR-0026: Move the database from SQLite to PostgreSQL

Status: **Parked 12-23: user kept SQLite; revisit on request.** (Was: proposed, design and plan only; nothing built.) · Date: 2026-12-23 · Source:
the user, via the PM: "change database to postgresql". · Reuses the Postgres findings of
ADR-0020's closed draft (#146, branch `docs/adr-0020-docker-deploy`), re-checked against
`main` c4463ff. Docker is **not** part of this decision.

## Context

The app is **live**: real money, a $1k Alpaca account, one backend process
(`com.tradingsystem.web`, `run_live.sh`) on the Mac, on SQLite:

- `backend/trading-live.db` is the live database. It is stamped `mode=live` with the
  account pin (`app_meta`).
- `backend/trading.db` is the archived paper database, never opened by the live service.

The code already half-supports Postgres:

- `asyncpg` is in `requirements.txt`;
- `db/base.py` only special-cases SQLite;
- `minute_store` picks the dialect's `insert`;
- models use the generic `JSON` and `DateTime(timezone=True)`.

But nothing has ever run on Postgres. These are SQLite-only today:

- **The single-trader lock** (ADR-0005), `engine/trader_lock.py`. It is an `fcntl.flock`
  next to the SQLite file, and it **skips the lock for any non-SQLite URL**.
- **Schema management.** `create_all` plus a hand-written `_ensure_added_columns`, with
  raw `ALTER TABLE` statements.
- **`app_meta`**, the mode and account stamp. It is raw SQL in `broker/account_mode.py`,
  not an ORM model.
- **The tests.** 53 of the 180 test files create their own `sqlite+aiosqlite` engines,
  and CI runs SQLite only.
- **Scripts that open the files directly:** `backend/scripts/copy_chart_history.py`,
  `repair_qqq_trade_rows.py`, `run_xsp_fly_backtest.py`, `scripts/run_live.sh` and
  `scripts/install_autostart.sh`.

## Decision (proposed)

### 1. Where Postgres runs: on this Mac, from Homebrew (recommended)

- **Homebrew `postgresql@<major>`**, started by its own LaunchAgent (`brew services`). It
  is headless and starts at boot without a login. Its layout and tools match the Linux
  packages, so a later VPS move is `pg_dump` / `pg_restore`.
  - Rejected: Postgres.app, a GUI app that needs a logged-in session.
  - Rejected: Docker (ADR-0020 is parked).
- **One pinned major version** everywhere: this Mac, CI and any later VPS. The current
  stable major at build time is proposed, and BACKEND pins it. The formula is excluded
  from `brew upgrade`. Upgrades restart Postgres, so they happen after hours only, by
  SYSTEM MAINTAINENCE, on the user's OK.
- **Never on the LAN.** Postgres listens on `127.0.0.1` and its Unix socket only, with
  `scram-sha-256` authentication. The data directory is on the internal disk.
- **Boot order.** The backend waits and retries (with an alert after 2 minutes) while
  Postgres starts. It never falls back to SQLite on its own.
- **Resources.** Small settings (`shared_buffers` 128 MB, a low `max_connections`).
  SYSTEM MAINTAINENCE measures the memory against PaperNest, which keeps priority.

### 2. Databases and roles

- **Separate databases, not schemas:**
  - `trading_live`: the live account;
  - `trading_paper_archive`: optional, decision D2. The paper archive can also stay as
    the SQLite file, which costs nothing, because SQLite stays supported for rollback.

  The stamp (`app_meta`) and the trader lock are per database. That separation is what
  keeps one account's rows away from another's decisions.
- **Roles:**
  - `ts_owner`: owns the schema; used only by migrations and SYSTEM MAINTAINENCE.
  - `ts_app`: reads and writes data; the backend.
  - `ts_readonly`: SELECT only; used for forensics, never by a trading path.

  This makes ADR-0008's rule, "only the live service writes the database", something the
  database enforces, not just a convention.

### 3. Schema and ORM

- **Driver:** `postgresql+asyncpg`.
- **The string-length audit (a hard gate).** SQLite ignores `VARCHAR(n)`; Postgres
  enforces it.
  - **Known blocker:** `xsp_fly_sessions.mode` is `String(8)`, but every XSP row stores
    `"alpaca_paper"` (12 characters). Live mode keeps that executor name. On Postgres
    **every XSP session insert would fail.** Fix: `String(16)`.
  - Many other columns are `String(8)` (statuses, `exit_reason`, `side`, `level`,
    `direction`, `ticker`). Tables added since #146 (`app_sessions`, `settings_audit`,
    `strategy_caps`) are unmeasured.
  - BACKEND measures the longest value of every String column on **read-only copies** of
    both databases. BACKEND adds a test that pins each model's lengths against the
    values the code writes. Over-length values fail; **nothing is ever truncated**.
- **Datetimes.** Stored as naive UTC text in SQLite; read back through `_aware()`.
  - On Postgres every column is `timestamptz`.
  - Every write must pass an aware UTC datetime. BACKEND checks every
    `datetime.combine(...)` and every naive `now()` passed to asyncpg.
- **NULL ordering.** Postgres puts NULLs last on ASC and first on DESC. Audit the nullable
  `order_by` columns, for example `entry_time desc` in `routers/strategies.py`.
  - Each must either sort the same, with an explicit `nulls_last()`, or be accepted.
- **Concurrency.** SQLite serializes writers; Postgres doesn't.
  - The idempotency that relies on unique-constraint `IntegrityError`s (sessions, the fund
    snapshot) behaves the same.
  - Races that SQLite masked can surface. Add concurrent-insert tests for both.
- **SQLite-only code:**
  - `check_same_thread` (already gated);
  - `minute_store`'s dialect switch (already done);
  - the raw `ALTER TABLE` statements in `_ensure_added_columns` (they must run on both);
  - the `app_meta` raw SQL (portable as written).

  There are no PRAGMAs and no `INSERT OR`, `julianday` or `strftime` in SQL.
- **Schema management.** Keep `create_all` plus `_ensure_added_columns` for the move, with
  the length test as the guard. After the move, `create_all` never alters a Postgres
  table, so the next column change is a real migration.
  - Decision D5: adopt Alembic now, with a baseline from the models, or as the first
    follow-up.
  - Proposed: as a follow-up, to keep this move small.

### 4. The single-trader lock on Postgres (a hard gate)

The lock is ADR-0005, amended. **`DATABASE_URL` must not point a live process at Postgres
until this is merged.** Otherwise real money runs with no single-trader lock, because
`trader_lock.py` skips the lock for non-SQLite URLs.

- **How it's taken:** `pg_try_advisory_lock(<fixed key per database>)` on **one dedicated
  connection** held for the life of the process, never from the pool. A pooled
  connection is reused, and the lock would go with it.
- **Keeping it alive:**
  - a 5 s `SELECT 1` heartbeat and TCP keepalives;
  - for `ts_app`, `idle_session_timeout = 0` and `idle_in_transaction_session_timeout = 0`.
- **If the connection is lost,** Postgres has already released the lock. The process
  **at once becomes an observer**: `trader_lock.is_observer()`, which already makes
  `trading_base()` refuse every write. It stops its workers and alerts.
- **Re-acquiring: decision D3.**
  - (a) Only a restart re-acquires. This is the simplest. But restarts are forbidden from
    09:30 to 16:00, so a Postgres hiccup in market hours stops new trading until after
    the close. Open positions stay protected by XSP's resting broker stops and QQQ's
    hold to expiry.
  - (b) A guarded re-acquire on a fresh dedicated connection, then the normal startup
    recovery (the R rows) and an alert. The process never trades between losing and
    re-taking the lock.
  - Proposed: (b), with a test for each step.
- **Observers stay observers:** no workers, no orders, no mutating requests, and
  `/health` reports `trader: false`. The backtest refresher and the monitors never take
  the lock.
- **The lock is per database.** It can't stop a SQLite process and a Postgres process
  trading the same account. Only the cutover's disable-and-check steps cover that.
- **The account pin** in `app_meta` is still checked at startup, exactly as #175 does on
  SQLite.

### 5. Data migration (a tool, rehearsed, verified)

- **Source:** a `sqlite3 .backup` taken with the service stopped. The tool:
  - opens it read-only;
  - refuses the real file paths;
  - refuses a target that isn't empty.
- **Which tables:** the source's **actual** table list, read from `sqlite_master`, not
  from `Base.metadata`. The tool fails on any table it doesn't handle. That covers:
  - `app_meta`, raw SQL, with the stamp **and account pin** copied as they are. Without
    it, the live process finds trade history with no stamp and refuses to start. It must
    never be "fixed" by re-stamping.
  - `minute_store`'s own metadata (`market_bars_1m`, ~91k+ rows, a composite key, copied
    in batches; and `minute_archive_symbols`), which carries the chart history;
  - every ORM table.
- **Copy rules:**
  - keep ids, then reset each serial sequence to `max(id)`;
  - JSON parsed and inserted as JSON, failing on any parse error;
  - datetimes parsed as UTC;
  - 0/1 converted to bool;
  - **fail on any over-length string**;
  - `app_sessions` is **not** copied (the user logs in again after cutover);
  - `settings_audit` is copied in full.
- **Verification report:**
  - per table: the row count, a checksum of canonicalized rows (UTC ISO datetimes, floats
    as repr, JSON with sorted keys), and `max(id)` against the sequence;
  - **app-level equality**, read through the app's own code on both databases:
    - each strategy's P&L, the journal calendar, `strategy_fee_actuals`, fund snapshots;
    - open sessions and their status, including `data.unsettled` and
      `data.close_unsettled`;
    - the ledger's net positions;
    - **the effective cap per strategy** (`strategy_caps`; a missing row would silently
      fall back to 1 and change real-money size);
    - the **active `system_flags`** (a lost halt flag could re-enable trading);
    - the `app_meta` stamp.

  The report must be clean before cutover.
- **The reverse tool** (Postgres to SQLite), built and rehearsed with the forward one, for
  rollback after live trading on Postgres has begun (section 8).

### 6. Secrets and backups

- **The password:**
  - Each role's password is in a 0600 file in the existing secrets folder
    (`~/Library/Application Support/TradingSystem/`, 0700), as #179 does for its tokens.
  - The backend builds the connection from a passwordless URL plus that file.
  - **Never** in the repo, `backend/.env`, the plist environment (visible in `ps eww`),
    a log line or an alert.
  - SYSTEM MAINTAINENCE's `psql` uses libpq's 0600 `~/.pgpass`, so no password is ever
    typed into a command.
  - No Claude session reads these files.
- **The monitors get no database credential.** TRADING MONITOR moves from reading the
  database file to `python -m scripts.monitor_get`, the read-only monitor API (ADR-0023).
  `ts_readonly` is for SYSTEM MAINTAINENCE's forensics only.
- **Backups:**
  - `pg_dump -Fc` of each database, nightly at 17:30 ET by a LaunchAgent, plus one before
    every restart and every migration;
  - kept 14 daily and 8 weekly (decision D6), in a 0700 folder, files 0600;
  - **a monthly test restore** into a scratch database, with the verification report run
    against it;
  - an off-Mac copy (an external disk or encrypted cloud) is decision D6. The dumps hold
    account data.

### 7. Tests and CI

- **A shared engine fixture** keyed off `DATABASE_URL`, replacing the 53 per-file SQLite
  engines.
- **The test guard** (`tests/__init__.py`) extended to refuse the production Postgres
  database names (`trading_live`, `trading_paper_archive`) and any role other than a
  `ts_test` role, as it refuses `trading.db` today.
- **CI runs the full suite on both** SQLite and a Postgres service of the pinned major
  version, until SQLite is retired after the rollback window.
  - Changing `.github/workflows/ci.yml` needs the `workflow` token scope. **The user runs
    `gh auth refresh -s workflow` themselves**; no session does.
  - Until then, the Postgres run happens locally in a worktree, on a scratch database,
    one suite at a time (`nice 19`).

### 8. Cutover (a live system)

The step-by-step runbook is `docs/process/postgres-cutover-plan.md`.

- **When:** after hours on a **non-trading day** (a weekend or holiday), on the user's OK.
  SYSTEM MAINTAINENCE does the restarts and VERSION CONTROL does the merges.
- **Preconditions:**
  - Kill reports `fully_flat`;
  - no `shares_open`;
  - empty `unsettled` and `close_unsettled`;
  - no working orders.
- **The dry run (decision D4):**
  - **Proposed, with no second Tastytrade session:**
    - the full suite on Postgres;
    - the migration rehearsed on copies, with a clean report;
    - an after-hours read-only boot of a migrated copy (`--lifespan off`, no broker keys,
      order routing off), comparing its endpoints with the live service's. The lock and
      the lock-loss policy are proven by step 2's tests on a scratch Postgres, never with
      the live keys;
    - the reverse tool rehearsed.
  - A market-hours **paper** session alongside live would need a second Tastytrade
    session. That was never probed (ADR-0024 superseded; ADR-0009 isolation), and it is
    not proposed unless the user wants it.
- **Rollback:**
  - **Before the first live trade on Postgres**, rollback is clean: point
    `DATABASE_URL` back at the untouched `trading-live.db` and restart.
  - **After it**, use the reverse tool, so the session rows and the QQQ unsettled refs
    that recovery depends on aren't lost. Roll back only when flat.
  - The rollback window is 10 trading days. After that, SQLite is retired from the live
    path. SQLite stays for local development only, and is a later decision.

## Effort (rough)

| Step | Who | Days |
| --- | --- | --- |
| 1. The length audit and fixes, the datetime/NULL-order/concurrency audit, the shared engine fixture, the test guard, the local Postgres run, the CI job (after the user's scope refresh) | BACKEND, QA | 2–3 |
| 2. The advisory lock and the lock-loss policy (D3), ADR-0005 amended | BACKEND | 1–1.5 |
| 3. The migration tool, the verification report and the reverse tool | BACKEND | 2–2.5 |
| 4. Ops: Homebrew Postgres and its LaunchAgent, roles, password files, `.pgpass`, the backend's password-file connection, `run_live.sh` / `install_autostart.sh` / the scripts given a Postgres branch or labelled "SQLite only", backups with a test restore, monitors moved to the API | SYSTEM MAINTAINENCE, BACKEND | 1.5–2 |
| 5. The rehearsal, then the cutover and a watched first session | SM, TRADING MONITOR | 1 + the cutover day |

Total: about **8–10 working days**, plus review. Each step is its own PR; step 2 is a
merge gate before any cutover.

## Risks

1. **Trading without a lock** if `DATABASE_URL` is switched before step 2 (section 4).
   Mitigation: a startup refusal in live mode when the database is Postgres and the
   advisory lock isn't held.
2. **The first live sessions on Postgres** expose a difference the suite missed.
   Mitigation: the full suite on Postgres, the rehearsal, a watched first session, and
   the rollback window.
3. **Migration mismatch,** for example a missing cap row, a lost halt flag or a missing
   stamp. Mitigation: the table list from `sqlite_master`, fail on unknown tables, and the
   app-level equality report.
4. **A Postgres outage in market hours** stops new trading (D3 (a)) or causes a recovery
   cycle (D3 (b)). Open positions stay protected by XSP's broker stops and QQQ's hold to
   expiry.
5. **Two traders on two databases** (an old SQLite agent and a new Postgres one).
   Mitigation: the cutover's disable-and-check steps.
6. **Secrets leaking** through the environment or logs. Mitigation: password files only,
   with a test that the URL in logs is masked.
7. **Mac resources and upgrades.** Mitigation: a pinned version, upgrades after hours
   only, and memory measured against PaperNest.

## Decisions for the user (via the PM)

- **D1.** Homebrew Postgres on this Mac (recommended) or Postgres.app.
- **D2.** Migrate the paper archive into `trading_paper_archive`, or leave it as the
  SQLite file (both work).
- **D3.** On a lost lock in market hours: (a) halt until a restart after hours, or (b) a
  guarded re-acquire plus recovery (proposed).
- **D4.** The dry run: the rehearsal without a paper session (proposed), or a market-hours
  paper session too, which needs a Tastytrade second-session probe first.
- **D5.** Alembic now or as the first follow-up (proposed: follow-up).
- **D6.** Backup retention (14 daily, 8 weekly proposed) and whether to keep an off-Mac
  copy.
- **D7.** The cutover date (a weekend or holiday after steps 1–4 are merged).
