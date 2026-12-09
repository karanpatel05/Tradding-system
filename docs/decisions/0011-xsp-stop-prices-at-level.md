# ADR-0011: XSP stop prices: trigger at level − 0.25, never fill above the level

Status: **Approved, not built.** The user decided on 2026-12-08, relayed by the PM. The XSP
session builds it as a separate PR.
Date: 2026-12-08 · Supersedes: the **XSP** prices in ADR-0006 (the trigger at level −
0.10, and the limit or capped close at level + max(0.30, 10%)). SPY (archived) is unchanged.

## Context

Under ADR-0006, each XSP short leg's Alpaca stop-limit triggers at the stop level
(1.5× entry) − $0.10, with its limit at the level + max($0.30, 10%). The app's
backstop closes with the same capped, stepped limit. Measured on 3 days, broker stops
filled 0.19–0.33 s after the triggering print, at +0.00 to +0.03 over the level. Alpaca
triggers option stops on **trade prints**, not the ask (XSP session's analysis,
2026-12-08).

## Decision

- **Broker stop-limit:**
  - trigger = stop level − **0.25**;
  - limit = **the stop level** (or a few cents below it), **never above it**;
  - both rounded down on XSP's tick ($0.01 below $3.00, $0.05 from $3.00).
- **App backstop:** its close limit is also capped at the stop level. It still never
  sends a market order on XSP.
- **Every app-sent XSP order uses the mid rule** (the user, 2026-12-08: "all xsp orders
  should retry to fill on new mid prices every sec for 5 times"). This covers the
  backstop close and the entry unwind:
  - 5 tries at the fresh mid, 1 s each;
  - then + 0.01, then + 0.02 for a buy-to-close (− for a sell);
  - **never above the stop price** for a short's close.

  Every resend is cancel-confirm, with no PATCH. The broker stop-limit itself is a
  resting order and isn't re-priced.
- **Unchanged from ADR-0006 and #43:**
  - the stub-quote pause and resume;
  - one closer at a time (every app close cancels the broker stop first);
  - the unknown-placement adoption, and the position guard before a close;
  - restart re-adoption;
  - backtests keep broker stops off.

## Consequences

- **Accepted risk: a gap can leave the leg open.** If the price jumps past the level, a
  limit at or below the level doesn't fill, and the leg stays open. The loss is then
  bounded by the wing (the fly's defined risk), not by the stop.
- **Earlier and more frequent triggers (flagged by the ARCHITECT).** The trigger moves
  from 0.10 to 0.25 below the level. Alpaca triggers on trade prints, and XSP
  at-the-money prints are noisy (on 12-07, prints moved 2.14 ↔ 2.56 within seconds). So
  stops will fire on moves that never reach the level more often than at −0.10. The
  stub-quote guard watches quotes, not prints, so it doesn't catch a single stray print.
  Measure it: count the stops triggered where the ask never reached the level.
- **Open question for the PM:** whether the kill switch and the daily-loss or
  pre-close flattens also follow the mid rule. They are emergency closes, which today use
  marketable limits. The ARCHITECT recommends keeping them marketable, because 5 s at
  the mid in an emergency adds risk.
- **The backstop rarely fills on its own.** It acts once the ask is at or over the
  level, confirmed 1 s later, and its limit can't exceed the level. In a moving market it
  will often rest unfilled. Its remaining job is to close a leg that comes back to the
  level, and to take over if the broker stop is rejected or cancelled.
- The limit at the level is marketable when the trigger fires (about 0.25 above the
  price then), so normal triggers should still fill in under a second.

## Where in the code (planned, XSP session)

- `backend/app/strategies/iron_fly/params.py`: offset and limit parameters for XSP;
- `runner._broker_stop_prices` and the backstop's stop-close limit, `logic.stop_close_limit`;
- `tests/test_xsp_broker_stops.py`: trigger and limit prices on both tick regimes, a
  limit never above the level, and a backstop capped at the level.
