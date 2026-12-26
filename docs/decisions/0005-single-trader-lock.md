# ADR-0005: Only one backend per database may trade (single-trader lock)

> **Changed by [ADR-0029](0029-remove-order-routing-switch.md)** (approved 2026-12-26, not built):
> holding the lock is no longer enough to trade; the process must also be armed.

Status: Accepted (PR #42, merged 2026-12-03 as 1245b95)
Date: 2026-12-03 · Source: PR #42

## Context

On 2026-12-03 a Claude-app preview of the `.claude/launch.json` "backend" configuration
ran from the main checkout. It used the real `backend/.env` and `trading.db`, next to the
live service. It ran the QQQ worker, placed its own QQQ order on the shared paper
account, wrote duplicate trade records and overwrote the session row. Nothing in the app
stops a second process from trading against the same database.

## Decision

- At startup the backend takes an exclusive, non-blocking `flock` on
  `<realpath of sqlite db>.trader.lock`, retrying for 5 s.
- If another live process holds it, this process runs as an **observer**:
  - no migrations, seeding, recovery, workers, expiry monitors or fund snapshot;
  - every order path refuses, and `trading_base()` raises as a backstop;
  - non-GET requests return 503;
  - `/health` reports `"trader": false` and the reason.
- The OS drops a `flock` when its holder dies, so a stale lock file never locks the
  service out.
- An unexpected OS error **fails open**: the backend trades without the lock and logs an
  error.
- Non-sqlite databases skip the lock. `TRADER_LOCK=off`, read from the process
  environment only, is the opt-out, and only the test package uses it.
- The "backend" preview moves to a scratch DB with `ENABLE_LIVE_ORDERS=false` and blank
  Alpaca keys.

## Consequences

- After every restart, SYSTEM MAINTAINENCE must check that `/health` shows
  `"trader": true`. An observer never promotes itself to trader.
- Observer mode raises one alert at startup (#57).
- (Resolved by ADR-0008, live since 2026-12-03.) The preview used to load the real
  `backend/.env`, and its routing and credential controls wrote that file. Now the
  preview loads `backend/.env.preview`, and only a process started with
  `TS_LIVE_SERVICE=1` that is not an observer can save settings.
- (Corrected 2026-12-03.) No code reads or writes `.session_store.json`. Each process
  holds its own in-memory Tastytrade session. What is shared is the OAuth pair in the
  real `.env`; see ADR-0009.
- The lock is a backstop. The team rule still applies: never run a backend on the real
  `.env` or DB.

## Where in the code

- `backend/app/engine/trader_lock.py`;
- `main.py` lifespan;
- `broker/orders.py` and `broker/alpaca_client.py` refusals;
- `.claude/launch.json`.
