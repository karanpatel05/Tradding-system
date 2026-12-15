# ADR-0018: XSP trades half days

Status: **Accepted** (#137, checked at b35a4c1), live on b6596d4 since 2026-12-15 16:59 ET (SYSTEM MAINTAINENCE's restart, relayed by the PM). The next half day,
2026-12-24, is in the calendar. · Date: 2026-12-15 · Source: the user's decisions, relayed by the PM · Amends:
ADR-0017's list of kept skips (XSP's half-day skip is removed).

## Context

XSP skipped every early-close (13:00 ET) day. The only thing that skipped them was the
`min_minutes_to_close` guard (240 min): at 09:45 on a half day only 195 min are left.
Everything else in the runner already uses each session's real close: `cal.close_time(d)`
returns 13:00 from the `EARLY_CLOSES` table, and the plan takes the earlier of that and the
0DTE contract's `stops_trading_at`. The user decided XSP trades half days, with a 12:30 entry
cutoff.

## Decision

- **Late-start guard:** `xsp_fly_min_minutes_to_close` drops from 240 to **60**. It still
  blocks a worker that first starts within 60 min of the close. Because the signal-time data
  wait (ADR-0017) can run for hours, it is measured at min(now, entry time + grace).
- **Entry cutoff relative to the close:** cutoff = min(15:00, close −
  `entry_fill_cutoff_before_close`), with `xsp_fly_entry_fill_cutoff_before_close` = **30
  min** (the user chose 12:30 over 12:00). Normal days keep 15:00; half days get 12:30. The
  15:00 ceiling stops the 30-min offset from moving normal days to 15:30. The same cutoff
  bounds the signal-time stub and data waits.
- **Unchanged, already close-relative:**
  - stops are watched until the session's close; broker stop-limits are DAY orders, so
    Alpaca expires them at the early close and the runner learns that from the broker's
    state, not a clock;
  - XSP has no pre-close flatten (`close_before_settlement` is off);
  - settlement is read at close + 60 s (13:01 on a half day), from the first XSP print at or
    after the close, falling back to the day's bar close;
  - the #118 end-of-day fill check runs right after settlement;
  - sizing, wings, stops and max loss don't depend on the time.
- **Calendar:** checked against nyse.com on 2026-12-15. The 2026–2027 holidays and early
  closes in `calendar.py` match: half days 2026-11-27, 2026-12-24 and 2027-11-26 (no
  2027-07-02 early close; 2027-12-24 is the observed Christmas holiday).

## Consequences

- XSP trades about three more days a year, each with a shorter window: entry until 12:30,
  stops until 13:00.
- **Unknown:** whether Alpaca's near-close 0DTE auto-liquidation (15:45 on normal days, seen
  on QQQ) fires around 12:45 on half days, or at all for cash-settled XSP. If it does, #52's
  broker-close booking already covers it. TRADING MONITOR logs it on the next half day.
- **Timing:** to trade 2026-12-24, the PR must merge and the service restart outside market
  hours by the evening of 12-23. Otherwise XSP skips that day, as before.

## Where in the code

`backend/app/strategies/iron_fly/params.py` and `backend/app/config.py` (the two settings),
`runner.py` (`_plan`'s guard, `_entry_cutoff`), `calendar.py` (unchanged). Tests in
`test_iron_fly_sim.py`. Settings as built in #137: `xsp_fly_min_minutes_to_close` = 60,
`xsp_fly_entry_fill_cutoff_before_close` = 30 (both validated ≥ 0), with
`entry_fill_cutoff` (15:00) kept as the ceiling. `validate()` refuses a cutoff that falls
at or before `entry_time` on a 13:00 half day. A test pins that an unfilled half-day
entry is cancelled and ends unfilled at 12:30.
