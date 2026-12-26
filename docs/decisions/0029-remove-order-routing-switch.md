# ADR-0029: Remove the order-routing switch; only the armed live service may send orders

Status: **Approved** by the user (2026-12-26, via the PM); not built. · Source: the user's
request to remove the order-routing switch completely · Plan: BACKEND · Code read at `main`
50d5aaa.

This changes ADR-0002, ADR-0005, ADR-0008, ADR-0014 and ADR-0025 (see "What this changes").

## Context

`ENABLE_LIVE_ORDERS` is a switch on the Connections screen, saved in `backend/.env`. When
it's off, the app simulates orders or sends nothing. It does two jobs:

1. **The user's switch.** On/Off, caps and Kill now do this job.
2. **A guard** that keeps tests, CI and previews from sending real orders. This job still
   needs doing.

**It is a weak guard.** Its default is on. A process also counts as the trader until
something says otherwise (`trader_lock`). So a backend started by hand, or a script, that
isn't given `false` can send orders with whatever keys it holds.

**It also blocks the wrong thing.** With the switch off, Kill sends nothing.

## Decision

### 1. The switch goes away

Orders always go to the configured Alpaca account. The controls left are:

- each strategy's On/Off;
- its cap, where 0 opens nothing;
- Kill, which stops the strategies and closes positions.

There is no longer one switch that sends nothing at all. The user approved this knowing it.

### 2. A process can't write to Alpaca until it is armed

`alpaca_client.trading_base()`, which every order and cancel already goes through, refuses
until the process is **armed**. The app's startup arms it once, when all of these hold:

- `TS_LIVE_SERVICE=1`, which the live launcher sets;
- the process isn't an observer of the trader lock;
- the account-mode startup check passed (`account_mode.startup_check`);
- the trader lock wasn't turned off on purpose (`TRADER_LOCK=off`).

**Startup arms right after the account check passes, before `_trader_services()` starts.**
Recovery, resumed strategies and the order stream all run inside `_trader_services()`. If
arming came later, they would be refused, and the stream would stop for good.

| Process | What it is | Can it send an order or a cancel? |
| --- | --- | --- |
| The live service | Armed | Yes |
| The live service, if it can't arm | A read-only observer, with an alert | No |
| Any process without the flag on `trading.db` or `trading-live.db` | A read-only observer. It never takes the trader lock | No |
| A backend started by hand on another database | Unarmed. It can change its own database | No, paper orders included. The user approved this |
| Tests, CI, previews, worktrees, scripts | Unarmed | No, even with real keys |

An observer already refuses Kill and every other change except sign-in and a saved cap, with
a clear reason. The third row
finishes ADR-0008's phase 2b, which the user approved on 2026-12-03. It also stops a
hand-started backend from taking the lock and turning the real service into the observer.

Reads aren't affected, except Alpaca's order-update stream, which uses the same check.

### 3. Kill, closes and stops gain no new way to be blocked

- Arming is never taken away while the process trades. The 09:15 account re-check still
  blocks new entries only.
- **The lock still fails open.** If its file can't be taken, the service trades on, and now
  also alerts. Requiring a held lock would let a folder-permission problem block Kill.

## The six conditions, and why each one matters

1. **Arming checks the facts itself.** It reads the flag, the observer state and a pass that
   only `main.py`'s startup records. Only that startup calls it, and a test pins both.
   - *Why:* if it trusted its caller, any script could arm itself with one call. The 09:15
     re-check runs the same account check, so it must not overwrite the recorded pass.
2. **It is disarmed once, at shutdown,** and nothing else disarms it.
   - First, everything that can still send is cancelled: the strategy workers, the Kill
     follow-up, the delivered-share close, the QQQ classification after a Kill, and the
     background tasks.
   - The disarm runs even if one of those steps fails. It comes before the Alpaca client is
     closed and the lock is released.
   - If the guard refuses a delivered-share close, that close stays pending. Today a refusal
     marks it failed, and it is never retried.
   - *Why:* releasing the lock resets the process to "trader". Without this it could still send
     orders while its replacement starts.
3. **A service that can't trade says so.** `/health` shows `trader: false`, and
   `/api/system/status` gives the reason. No worker starts, and turning a strategy on is
   refused.
   - The alert doesn't rely on the flag alone, because a missing flag is the likeliest cause.
     Live mode, or either real database, without the flag alerts too.
   - The alert names every unfinished trading day, because nothing is managing it.
   - *Why:* the service would also be unable to Kill. After a crash, macOS restarts it and
     nobody checks `/health`.
4. **Kill never makes the app look flat when it isn't.**
   - A trade record is closed only when the broker shows the position is gone. If the closing
     orders were refused or failed, or the broker can't be read, the record stays open.
   - The refusal has its own error type, a kind of `PaperLockError`, and its reason reaches the
     user. Today that text is replaced by one about the wrong Alpaca address.
   - *Why:* the user would stop looking.
   - **This is wrong today, before any of this work.** See "First" in the rollout.
5. **The test network block covers what it can't see.** It is a Python audit hook in the test
   package. It refuses every network connection and every name lookup, this machine included.
   - It refuses to load uvloop, whose connections it can't see.
   - It records each refusal. The app treats a refused connection like any network error, so a
     test can't tell them apart from the result.
   - Subprocesses don't get the hook. One helper starts them all, with the live flag, live
     keys, account mode and proxy settings removed.
   - *Why:* a local proxy, uvloop or a subprocess could each carry a real request out while the
     block looked healthy.
6. **The proof test can't carry a real key.** It arms a process, calls every order function with
   the real HTTP client, and passes only if the block recorded a refusal for each one.
   - The test package clears `ALPACA_ACCOUNT_MODE`, `APCA_LIVE_*`, `TS_REPO` and the proxy
     settings, and points the live key file at a path that doesn't exist.
   - Before sending, the test checks that the request headers hold its made-up keys, in both
     paper and live mode.
   - *Why:* this test exists to find out whether the block works. In live mode the app reads
     the real key file, so if the block failed, the request that got out could carry real keys.

**How tests arm a process:** one named fixture sets the state directly and always clears it.
Every test ends with a check that the process is unarmed. The scan allows that one fixture.

## A leftover `ENABLE_LIVE_ORDERS=false`

For one release after the switch goes, a leftover `false` **blocks new entries only**, with a
clear reason and an alert. Kill, closes and stops keep working.

- **It goes only where entries are checked.** The switch's checks in `routing_block()` and
  `kill_share_close._blocked()` are deleted, not converted. Those also gate closes, stops and
  the delivered-share close.
- **It is its own block.** The 09:15 block lasts one day and is cleared when that check passes.
- **It is visible:** `/api/system/status` shows it under `entries_blocked`, and
  `live_orders_enabled` reads false while it applies.
- Ignoring it would start real trading for someone who had turned routing off. Making the
  process an observer would block Kill.

It should never fire: before that restart, SYSTEM MAINTAINENCE confirms that the running
service reports `live_orders_enabled: true`.

## Rollout

The guard and the switch never change in the same restart.

**First: a fault that exists today.** After a Kill, `dashboard.kill_switch` calls
`close_open_trades` even when the closing orders failed. That keeps the records of XSP and SPY
legs the broker still holds, but closes QQQ's. The Kill result and its follow-up alert do say
the account isn't flat, but the Positions screen stops showing the spread.

| PR | Who | What |
| --- | --- | --- |
| First | BACKEND, QQQ LIVE | Fix Kill's records (condition 4). Its own PR, live before or with A |
| A | BACKEND | The guard and the test network block. The switch stays |
| | | Live for at least one full QQQ day: entry, hold and the next morning's booking |
| B | FRONTEND | Remove the switch and the "Simulated" wording. Ships before or with C |
| C | BACKEND | Remove the switch's code and the simulated branches |
| D | BACKEND | Drop the last compatibility pieces, once outside readers are updated |

- **During C's release:** `/api/system/status` keeps `live_orders_enabled`, marked
  deprecated and true unless the leftover block applies, and `PUT /api/system/live-orders` answers 410. An old open tab and the existing
  checks keep working.
- **The restart for A happens only when flat.** SYSTEM MAINTAINENCE checks `trader: true`
  right after it, and rolls back at once if it isn't.
- **Nothing goes live before Monday 12-28's 10:30 ET entry.** The earliest is A, after 17:05 ET
  that day (ADR-0007).
- **Rollback** is a plain revert. There is no database change.
- CODE REVIEWER reviews every PR. QQQ LIVE and XSP review their own executors in A and C.

## Tests

- **Every order function** refuses in an unarmed process, with nothing sent.
- **Before and after:** Kill, share closes, protective stops and flatten send the same requests
  in an armed process, for both strategies.
- **A code scan** fails if anything but startup and the one fixture arms the process, or if
  the Alpaca keys or trading address are used outside `alpaca_client` and the order stream.
  Existing read-only clients (calendar, account status, backtest scripts) are on a short list
  and may only read. Looking for "POST" and "DELETE" alone would miss a write added to one of
  those.
- **With a leftover `false`:** a QQQ close, an XSP stop, flatten and the delivered-share close are
  all still sent. Neither a 09:15 pass nor a new day lifts the entry block.
- **The six conditions** and the leftover-setting block each have their own test.

## What this doesn't do

- **It stops accidents, not intent.** Anyone who sets `TS_LIVE_SERVICE=1` by hand can arm a
  process.
- **A full QQQ day doesn't prove everything.** It shows entry, hold and booking on live. Kill,
  protective stops and every XSP order (its live cap is 0) rest on the tests.
- **It doesn't cover scripts that open a database file directly.** They can't send orders, but
  they can still change records.
- **It doesn't make the hosted (Postgres) setup safe.** That database has no trader lock, so
  every copy would arm. That plan is parked, and it needs its own single-trader rule first.

## What this changes

| ADR | Change |
| --- | --- |
| 0002 | It names this switch as one of two global stops. Kill is now the only one |
| 0005 | Holding the lock isn't enough to trade: the process must also be armed |
| 0008 | Finishes phase 2b, for `trading-live.db` as well as `trading.db` |
| 0014 | The order stream no longer depends on the switch. It needs its own setting, the keys and an armed process |
| 0025 | Order routing is no longer a setting |

PR C also updates the documents that describe the switch as it works today:
`docs/architecture/overview.md`, `docs/process/testing.md`,
`docs/process/review-checklist.md` and `docs/cloud-deployment.md`.
