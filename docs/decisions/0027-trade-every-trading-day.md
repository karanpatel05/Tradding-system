# ADR-0027: Trade every trading day, half days included, live and in backtests

Status: **Approved** by the user (2026-12-24, via the PM); not built.

The user's words: "even short day should be traded, even in backtest and live should trade
every trading day."

This covers QQQ (`qqq_credit_spread`) and XSP (`xsp_iron_fly`). It builds on ADR-0018 (XSP
trades half days) and ADR-0022 (QQQ holds to expiry).

## Context

A read-only survey of `main` 08c95a4 found that live trading already trades half days
(13:00 ET closes) for both strategies. The remaining skips are calendar ones.

**Already correct:**

- **QQQ live and QQQ backtest.** `qqq_credit_spread/logic.py:43–60` builds each day from
  `exchange_calendars` XNYS (pinned in `constraints.txt`). On a half day the times shift:
  close 13:00, final close 12:50, entry deadline `min(15:00, 12:50)`, the 12:44 watch
  window (`runner.py:140`) and the 12:59 classification bar (`runner.py:3215`). The QQQ
  backtest (`scripts/qqq_backtest_days.py`, `services/qqq_backtest_report.py`) includes
  half days and settles at 13:00.
- **XSP live** (ADR-0018). Entry is at 09:45, the entry cutoff is `min(15:00,
  close − 30 min)` (12:30 on a half day) and settlement is at the 13:00 close.

**Calendar skips to remove:**

1. **The XSP calendar is a hand-coded list that fails closed.** `iron_fly/calendar.py`
   covers only 2024–2027. `is_trading_day` and `skip_reason` (lines 40–46, 62–64) return
   "calendar not configured" for any other year. From 2028-01-03, XSP would therefore skip
   every day, live (`runner.py:216`, `:650`) and in the in-app backtest (`backtest.py:30`,
   `:144`, `:163`, `:208`). The Tastytrade streamer reads it too
   (`tastytrade/streamer.py:264`).
2. **The XSP full backtest skips every half day.**
   - `scripts/xsp_full_bt.py:44` sets `MIN_MINUTES = 240`, and lines 77–79 skip any day
     with fewer minutes than that from 09:45 to the close.
   - The settle bar is hardcoded to 15:55 (lines 81–84, 88, 96), so a half day would also
     fail as a data gap.
   - The method text says half days are skipped (`services/xsp_full_backtest.py:117`,
     `scripts/xsp_full_bt_report.py:263`).
3. **A second hand-written holiday list** in `services/market.py:33–45` (`NYSE_HOLIDAYS`,
   2026–2027) **fails open**: an unlisted holiday shows as a trading day. It isn't a
   strategy skip, but it is a third calendar that can disagree with the other two.

## Decision

### 1. Only calendar skips go; the safety skips stay

**Removed:** every skip because a day is a half day, or because a year isn't in a
hand-written list.

**Kept** (the user's choice, 2026-12-24). These are not calendar skips. A day with no
direction, no price or a deliberate stop can't be traded safely:

- the user's Pause, or a cap of 0;
- the fund snapshot is unavailable;
- a late start, recorded as `missed`;
- QQQ's no-signal days: a flat first hour, a short strike in the money at entry, no option
  quote, or a credit ≤ 0;
- XSP's data holds and its daily-loss halt (ADR-0017).

Exchange holidays and weekends remain non-trading days.

### 2. One shared exchange calendar

BACKEND builds one shared calendar module, backed by `exchange_calendars` XNYS. It is
already a pinned dependency and what QQQ uses. It provides, for any date:

- whether the day is a session;
- the session open and close (ET, aware);
- whether the day closes early.

**Who reads it:**

- both strategies, live and in their backtests;
- `services/market.py` (status and `regular_session_close`);
- the Tastytrade streamer.

**What it replaces:**

- **`iron_fly/calendar.py`'s lists.** The existing 2024–2027 lists become a test that
  cross-checks the library. The test keeps the observance cases libraries tend to get
  wrong, such as 2027-12-24, a Friday observed for Christmas on a Saturday.
- **QQQ's own `logic._xnys()`**, which moves onto the shared module.
- **`market.py`'s `NYSE_HOLIDAYS`.**

**Behaviour:**

- **The range is explicit, never the library's default.** By default
  `exchange_calendars` uses a rolling window, about today − 20 years to today + 1 year.
  Built today, XNYS ends on **2027-12-23**. QQQ's `_xnys()` is cached for the life of the
  process, so today's QQQ would fail closed from 2027-12-27, even before calendar.py's
  2028 cliff. A process left running for over a year, or a request more than a year
  ahead, would hit the end sooner still (CODE REVIEWER, #216). So the shared calendar:
  - is built with explicit bounds: `start` no later than the earliest backtest data
    (BACKEND sets it from the data; 2015-01-01 proposed), and `end` = today + 2 years;
  - is rebuilt at startup and again when the ET date changes (the cache is keyed by the
    build date);
  - fails closed outside those bounds, as now. No hand list is kept;
  - **runs a daily boundary check.** Each morning it resolves the session for today + 30
    days. If that lookup fails or falls outside the range, it sends an alert, about 30
    days before any process could reach the end.
- **A holiday-rule change needs a library upgrade.** A new holiday (as Juneteenth was in
  2022) or a changed observance only arrives with a new `exchange_calendars` version.
  BACKEND bumps the pinned version after hours, with the cross-check test. The Alpaca
  morning cross-check, below, catches a stale rule on the day.
  **Who watches:** BACKEND owns it. It checks the `exchange_calendars` releases each
  quarter and whenever an exchange announces a holiday change. Any Alpaca cross-check
  mismatch alert sends BACKEND to check for a new release.
- **The live morning check.** Each trading morning, before the first entry, the live
  process compares the day's open and close with Alpaca's `GET /v2/calendar`.
  - On a mismatch it alerts, and **the earlier close wins**.
  - If Alpaca's calendar can't be read, the library's times are used, with a warning.
- **XSP's per-contract check stays.** XSP still compares the contract's own
  `stops_trading_at`, and the earlier of the two times wins.

### 3. Half-day times (derived from the session close, never from 15:xx constants)

On a 13:00 close:

| | QQQ | XSP |
| --- | --- | --- |
| Entry | 10:30 (open + 1 h) | 09:45 |
| Last entry | 12:50 (`min(15:00, final close)`) | 12:30 (`min(15:00, close − 30)`) |
| Management | Held to expiry (ADR-0022); watch-only pass 12:44–13:04 | Broker stop-limits until the close |
| Close / settle | Expiry at 13:00; classification at 13:04 from the 12:59 bar | Cash settlement at the 13:00 SPX/10 close |
| Kill | Flatten 12:44–13:00; deferred 13:00–13:04; out-of-hours path after 13:04. To verify in QQQ LIVE's half-day test pass that the kill path derives these from `plan.close`, not 15:xx constants | Unchanged |

Notes:

- XSP index options may trade until 13:15 on an early-close day. The strategy uses the
  earlier of the calendar and contract times (13:00), which is conservative and unchanged.
- **Alpaca's 0DTE auto-liquidation** starts about 15 minutes before a normal close (about
  15:45). Its half-day start isn't confirmed. QQQ LIVE confirms it from Alpaca's docs or
  support and records it. The 12:44 watch already begins before a 12:45 equivalent.

### 4. Backtests

- **The XSP full backtest:**
  - Drop `MIN_MINUTES = 240`, and use live's rule instead (`min_minutes_to_close` 60, the
    entry cutoff at `close − 30`).
  - Settle from the bar at `close − 5 min` (12:55 on a half day), or from the official
    SPX/10 close when it's known.
  - Check stops until the shared calendar's session close. Both 15:55 literals in
    `xsp_full_bt.py` (the settle bar and the stop scan's end) go.
  - Update the method text in both files.
  - A half day with no usable option prints is a **data gap**, reported as one. It is
    never a rule skip.
- **The in-app XSP backtest** follows automatically once it reads the shared calendar.
- **The QQQ backtest** needs no change.
- **How much history this affects:** about 3 half days a year (around July 4, the day
  after Thanksgiving, and December 24). For 2024–2026 that's 8 days: 2024-07-03,
  2024-11-29, 2024-12-24, 2025-07-03, 2025-11-28, 2025-12-24, 2026-11-27 and 2026-12-24.
  BACKEND counts the exact number over the backtest's full range.
- **The refresher** (`com.tradingsystem.backtest-refresh`):
  - its plist doesn't change;
  - after the code merges, **one full re-run** of the XSP backtest adds the past half
    days, because the refresher adds only each new day. BACKEND runs the re-run, and SYSTEM
    MAINTAINENCE handles any job restart, after hours;
  - BACKEND checks that `refresh_xsp_backtest`'s day selection doesn't filter out half
    days.

## Build

| Who | What | Effort |
| --- | --- | --- |
| BACKEND (first) | The shared XNYS calendar and the Alpaca morning cross-check; `market.py` on it; the XSP full-backtest change, the re-run and the half-day count | 1.5–2 days |
| XSP (after BACKEND) | `iron_fly` on the shared calendar (runner, backtest, streamer); tests for a 2028 day and a half day | 0.5–1 day |
| QQQ LIVE (in parallel, then after BACKEND) | Move `logic._xnys()` onto the shared calendar, after BACKEND's module lands. No other logic change expected. A half-day test pass (entry, deadline, watch, the 13:04 classification, the kill windows derived from `plan.close`). Confirm Alpaca's half-day liquidation time | ~0.5–1 day |

CODE REVIEWER reviews each PR. Merges go through VERSION CONTROL on the user's OK.
Restarts go through SYSTEM MAINTAINENCE, never from 09:30 to 16:00 ET.

## Tests (each labelled with this ADR)

- **2028 sessions.** A trading day in 2028 is a session for both strategies, and its
  times come from the library.
- **The calendar's bounds.** A calendar built "today" with today + 2 years resolves
  today + 400 days. The day after the end fails closed. The daily boundary check alerts
  when today + 30 days is out of range, and a date change triggers a rebuild.
- **Half days.** Each half day from 2024 to 2026 produces the times in section 3, for
  both strategies.
- **The Alpaca cross-check.** A mismatch alerts and the earlier close wins. An
  unreadable Alpaca calendar falls back to the library's times, with a warning.
- **The backtest.** The XSP full backtest includes a half day and settles it from the
  12:55 bar. A half day with no option prints is a gap, never a rule skip.
- **The safety skips** in section 1 are unchanged. Existing tests pin them, and none are
  removed.

## Risks

- **The library could be wrong or stale** about a future early close, or about a new
  holiday rule until the pinned version is upgraded. The Alpaca morning
  cross-check alerts on any mismatch, the earlier close wins, and XSP's contract check
  also applies.
- **Half-day liquidity is thinner,** with wider quotes near 13:00. Both strategies' quote
  sanity checks and existing guards stay.
- **Alpaca's half-day auto-liquidation time** is unconfirmed until QQQ LIVE checks it.
