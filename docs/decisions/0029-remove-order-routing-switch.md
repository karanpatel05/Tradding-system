# ADR-0029: Remove the order-routing switch; only the armed live service may send orders

Status: **Approved** by the user (2026-12-26, via the PM). Everything up to A2 is live
since 2026-12-26; B and C are built and ship together; D follows. · Source: the user's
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
| The live service, if it can't arm | An observer, with an alert | No |
| Any process without the flag on a real database | It refuses to start | No |
| A backend started by hand on another database | Unarmed. It can change its own database | No, paper orders included. The user approved this |
| Tests, CI, previews, worktrees, scripts | Unarmed | No, even with real keys |

Reads aren't affected, except Alpaca's order-update stream, which uses the same check.

### 3. Without the flag, a process won't open a real database

The two real databases are `trading.db` and `trading-live.db`. A process without
`TS_LIVE_SERVICE=1` stops with a clear message: use a copy under another name.

- **Why it refuses rather than opening read-only.** An observer still writes sign-ins and saved
  caps. It also can't tell whether the live service is running, so its alerts would be false.
- **Where the check is:** where the app creates its database engine (`app.db.base`), on the
  resolved address. It refuses as soon as that module is imported, on purpose, so it also covers
  `uvicorn --lifespan off`, which skips startup. `TRADER_LOCK=off` doesn't affect it.
  - It must not go in the settings. `monitor_get` is run with a real database address but never
    opens a database, and a check there would break the monitoring.
  - The QQQ refresh scripts import that module only for constants. They set a throwaway address
    first, as the XSP scripts already do.
- **How a database is recognised:** by the file name after links are resolved, ignoring upper
  and lower case. `file:` addresses are read the same way. A SQLite address that can't be parsed
  counts as real. In-memory and empty addresses don't, and a relative path is resolved from the
  current folder.
  A hard link under another name is not recognised.
- **The effect on previews:** a copy named `trading.db` is refused too, so copies need another
  name.
- **Tests use the same check,** and still refuse to run with no address set. Today their guard looks
  for the text "trading.db", which `trading-live.db` doesn't contain. The Kill fix closes that gap
  first.

This finishes ADR-0008's phase 2b, which the user approved on 2026-12-03 as read-only. If the
launcher ever lost the flag, the service would not start, and macOS would keep trying every
15 seconds. SYSTEM MAINTAINENCE would see that at the restart.

### 4. When the live service can't arm

- **A real mismatch** (keys, account, address, database stamp) makes it an observer at once, as
  today.
- **A passing failure** (no network, a timeout, a busy or failing Alpaca, a reply that isn't
  Alpaca's) is retried in place **with no time limit**, at most a minute apart.
  When it clears, the service starts normally the same day, with nobody touching it.
  - *Why:* today one failed request at startup stops trading for the whole day, for example when
    the Mac boots before the network is up. An outage can last an hour or more.
  - Late entries stay forbidden. An open position is managed and booked as usual.
  - The account check returns which kind of failure it was. Today a lost connection and a wrong
    key give the same text.
  - **While it waits,** the service holds the trader lock and nothing answers, `/health` included.
    So "no answer" can mean waiting, and `trader: false` means refused. It alerts once after 5
    minutes. Kill couldn't reach Alpaca then either.
- **A locked database, or a crash in the check itself,** is retried for 3 minutes and then
  refused with its reason, so a permanent fault never leaves the service with no answer.
  (Changed after approval, on the PM's instruction, 2026-12-26.)
- **It doesn't restart itself.** The launcher fetches the newest `main` at every start until
  ADR-0030 is live, so a self-restart could put code live without the user's OK.
- **As an observer it still accepts** sign-in and a saved cap. Kill and On/Off return 503 with
  the reason, so closing a position means using Alpaca's own app. A cap of 0 stops entries once
  the service trades again.
- **What is lost meanwhile:** that day's 09:30 balance snapshot, the P&L line and the calendar
  check. The QQQ expiry booking and the fees catch up at the next good start.

### 5. Kill, closes and stops gain no new way to be blocked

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
     follow-up, the delivered-share close, the QQQ classification after a Kill, and every
     background task. That includes the two `main.py` starts without keeping a handle
     (`refresher` and `alpaca_refresher`).
   - The disarm runs even if one of those steps fails. It comes before the Alpaca client is
     closed and the lock is released.
   - If the guard refuses a delivered-share close, that close stays pending. Today a refusal
     marks it failed, and it is never retried.
   - *Why:* releasing the lock resets the process to "trader". Without this it could still send
     orders while its replacement starts.
3. **A process that can't trade says so.** This covers the live service as an observer and a
   hand-started backend on another database.
   - `/health` shows `trader: false`, and `/api/system/status` gives the reason in its own
     words, not the lock's or the account check's.
   - No strategy worker starts, and nothing that belongs to the Alpaca account; market-data,
     archive and calendar tasks still run. Turning a strategy on is refused.
   - The live service also alerts and names every unfinished trading day, because nothing is
     managing it. The alert is still sent if that list can't be read.
   - *Why:* the service would also be unable to Kill. After a crash, macOS restarts it and
     nobody checks `/health`. Alerts are recorded only inside the app today, so TRADING
     MONITOR's check matters as well.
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
     settings. A fixture that applies to every test makes `live_file_path()` return a missing
     path. The run also refuses to start if the checkout holds a `.env.live`.
   - Before sending, the test checks that the request headers hold its made-up keys, in both
     paper and live mode.
   - It turns the old switch on while that still exists. Otherwise the app would refuse each order
     before it reached the block.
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
- **Only an armed service applies it,** so tests and previews that still set it aren't affected.
  PR C removes it from those.
- **Anything but a clear "true" counts as `false`:** an emptied or mistyped line must block
  entries, not stop the service from starting.
- **To clear it,** delete the whole line from the settings file and restart.
- **It is visible:** `/api/system/status` shows it under `entries_blocked`, and
  `live_orders_enabled` reads false while it applies.
- Ignoring it would start real trading for someone who had turned routing off. Making the
  process an observer would block Kill.

It should never fire: before that restart, SYSTEM MAINTAINENCE confirms that the running
service reports `live_orders_enabled: true`.

## Rollout

The guard and the switch never change in the same restart. Each row below is its own PR and its
own restart, in this order, except B and C, which can share one.

**First: a fault that exists today.** After a Kill, `dashboard.kill_switch` calls
`close_open_trades` even when the closing orders failed. That keeps the records of XSP and SPY
legs the broker still holds, but closes QQQ's. The Kill result and its follow-up alert do say
the account isn't flat, but the Positions screen stops showing the spread.

| PR | Who | What |
| --- | --- | --- |
| First | BACKEND, QQQ LIVE | Fix Kill's records (the first point of condition 4), and the tests' database guard |
| Second | BACKEND | The startup retry (section 4) |
| Third | BACKEND, SYSTEM MAINTAINENCE | The released version (ADR-0030) |
| A1 | BACKEND | The guard with the six conditions, and the test network block. The switch stays |
| | | Live for at least one full QQQ day: entry, hold and the next morning's booking |
| A2 | BACKEND | Refuse to open a real database without the flag (section 3) |
| B | FRONTEND | Remove the switch and the "Simulated" wording. Ships before or with C |
| C | BACKEND | Remove the switch's code and the simulated branches |
| D | BACKEND | Drop the last compatibility pieces, once outside readers are updated |

- **During C's release:** `/api/system/status` keeps `live_orders_enabled`, marked
  deprecated and true unless the leftover block applies. `PUT /api/system/live-orders` answers
  410. An old open tab and the existing checks keep working.
- **Why A is split.** The two parts fail in different ways, and A2 could stop the service from
  starting at all. Until A2 is live, a process without the flag can still open a real database and
  take the trader lock, as today. It can't send orders, and it sends no alert about unfinished days.
- **The restart for A1 happens only when flat.** Flat means that Alpaca shows no option position,
  no delivered QQQ shares and no working app order.
  - A QQQ day that only waits for its morning booking counts as flat. A pin day doesn't, until
    it is booked.
  - SYSTEM MAINTAINENCE checks `trader: true` right after the restart and again before 09:15 ET
    the next trading day. If it isn't true, it rolls back at once.
- **Nothing goes live before Monday 12-28's 10:30 ET entry.** The earliest is the Kill fix, after
  17:05 ET that day (ADR-0007).
- **Rollback** is a plain revert. There is no database change.
- CODE REVIEWER reviews every PR. QQQ LIVE and XSP review their own executors in A1 and C.

## Tests

- **Every order function** refuses in an unarmed process, with nothing sent.
- **Real databases:** each way of naming one (upper case, a link, a `file:` address, an unreadable
  address) is refused without the flag, including with `TRADER_LOCK=off` and `--lifespan off`.
- **Startup:** a passing failure is retried and then arms. A mismatch is never retried.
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
- **It doesn't cover scripts that open a database file directly,** without the app's database
  setup. They can't send orders, but they can still change records.
- **It doesn't make the hosted (Postgres) setup safe.** That database has no trader lock, so
  every copy would arm. That plan is parked, and it needs its own single-trader rule first.

## What this changes

| ADR | Change |
| --- | --- |
| 0002 | It names this switch as one of two global stops. Kill is now the only one |
| 0005 | Holding the lock isn't enough to trade: the process must also be armed |
| 0008 | Finishes phase 2b, for both real databases. A process without the flag refuses to start on one, instead of opening it read-only |
| 0014 | The order stream no longer depends on the switch. It needs its own setting, the keys and an armed process |
| 0025 | Order routing is no longer a setting |

PR C also updates the documents that describe the switch as it works today:
`docs/architecture/overview.md`, `docs/process/testing.md`,
`docs/process/review-checklist.md` and `docs/cloud-deployment.md`.

A2 updates the preview instructions, because from then on a copy named `trading.db` won't open.
