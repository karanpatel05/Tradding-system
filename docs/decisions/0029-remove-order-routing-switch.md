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

| Process | Can it send an order or a cancel? |
| --- | --- |
| The live service | Yes, once startup has armed it |
| Tests, CI, previews, worktrees, scripts | No, even with real keys |
| A backend started by hand | No, paper orders included. The user approved this |

Reads aren't affected, except Alpaca's order-update stream, which uses the same check.

### 3. Kill, closes and stops gain no new way to be blocked

- Arming is never taken away while the process trades. The 09:15 account re-check still
  blocks new entries only.
- **The lock still fails open.** If its file can't be taken, the service trades on, and now
  also alerts. Requiring a held lock would let a folder-permission problem block Kill.

## The six conditions, and why each one matters

1. **Arming checks the facts itself.** It reads the flag, the observer state and the startup
   check's stored pass. Only `main.py`'s startup calls it, and a test pins that.
   - *Why:* if it trusted its caller, any script or test could arm itself with one call, and
     the guard would be a convention rather than a check.
2. **It is disarmed once, at shutdown,** after the workers stop and before the lock is
   released. Nothing else disarms it.
   - *Why:* releasing the lock resets the process to "trader". Without this step it could
     still send orders after giving up the lock, while its replacement starts.
3. **An unarmed process says so.** `/health` shows `trader: false`, `/api/system/status`
   gives the reason, no worker starts or resumes, and turning a strategy on is refused. If the
   live service fails to arm, it alerts.
   - *Why:* otherwise it looks healthy and silently doesn't trade. On the live service it
     would also be unable to Kill, so this must be noticed at once.
4. **Kill in an unarmed process never reports flat.** It says it could not send, and why. Each
   direct cancel handles the refusal (`kill_share_close.py`, `alpaca_executor.py`, the QQQ
   `broker.py`).
   - *Why:* a Kill that wrongly reports flat is worse than one that fails. The user would stop
     looking.
5. **The test network block covers what it can't see.** The block is a Python audit hook that
   refuses connections off this machine.
   - It can't see uvloop's connections, so the run fails if uvloop is used.
   - It doesn't reach subprocesses, so a test checks that those start unarmed.
   - *Why:* uvloop is installed. Without this, the block could pass its own test and still let
     a real request out.
6. **The proof test uses made-up keys only.** It arms a process and calls every order function
   with the real HTTP client, and passes only if the block stopped each one.
   - *Why:* this test exists to find out whether the block works. If it doesn't, the request
     that gets out must not carry a real key.

## A leftover `ENABLE_LIVE_ORDERS=false`

For one release after the switch goes, a leftover `false` **blocks new entries only**, with a
clear reason and an alert. Kill, closes and stops keep working.

- Ignoring it would start real trading for someone who had turned routing off.
- Making the process an observer would block Kill.
- It is its own block. The 09:15 block lasts one day and is cleared when that check passes.

It should never fire: before that restart, SYSTEM MAINTAINENCE confirms that the running
service reports `live_orders_enabled: true`.

## Rollout

The guard and the switch never change in the same restart.

| PR | Who | What |
| --- | --- | --- |
| A | BACKEND | The guard and the test network block. The switch stays |
| | | Live for at least one full QQQ day: entry, hold and the next morning's booking |
| B | FRONTEND | Remove the switch and the "Simulated" wording. Ships before or with C |
| C | BACKEND | Remove the switch's code and the simulated branches |
| D | BACKEND | Drop the last compatibility pieces, once outside readers are updated |

- **During C's release:** `/api/system/status` keeps `live_orders_enabled: true`, marked
  deprecated, and `PUT /api/system/live-orders` answers 410. An old open tab and the existing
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
- **A code scan** fails if anything writes to Alpaca without going through `trading_base()`, or
  if anything but startup arms the process.
- **The six conditions** and the leftover-setting block each have their own test.

## What this doesn't do

- **It stops accidents, not intent.** Anyone who sets `TS_LIVE_SERVICE=1` by hand can arm a
  process.
- **A full QQQ day doesn't prove everything.** It shows entry, hold and booking on live. Kill,
  protective stops and every XSP order (its live cap is 0) rest on the tests.
- **It doesn't protect the database.** A backend started by hand on `trading.db` can still write
  records there. That half of ADR-0008's phase 2b stays open.

## What this changes

| ADR | Change |
| --- | --- |
| 0002 | It names this switch as one of two global stops. Kill is now the only one |
| 0005 | Holding the lock isn't enough to trade: the process must also be armed |
| 0008 | Replaces the order half of phase 2b. The database half stays open |
| 0014 | The order stream no longer depends on the switch. It needs its own setting, the keys and an armed process |
| 0025 | Order routing is no longer a setting |

PR C also updates the documents that describe the switch as it works today:
`docs/architecture/overview.md`, `docs/process/testing.md`,
`docs/process/review-checklist.md` and `docs/cloud-deployment.md`.
