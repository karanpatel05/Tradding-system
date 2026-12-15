# ADR-0019: Re-center an unfilled XSP fly on the live spot

Status: **Accepted** (#138, checked at 32e9224), live on b6596d4 since 2026-12-15 16:59 ET (SYSTEM MAINTAINENCE's restart, relayed by the PM). · Date: 2026-12-15 · Source: the user's decision,
relayed by the PM · Supersedes: "strikes are fixed at the signal" (ADR-0010's final rule,
ADR-0016, ADR-0017) **for XSP entries with nothing filled**.

## Context

Under ADR-0017, XSP's entry works at the natural credit until filled or the cutoff, on the
strikes chosen at 09:45. On paper, a 4-leg combo at the natural doesn't always fill at once:
on 2026-12-15 it rested from 09:45:00 to 09:56:45 (479 refreshes) while the spot moved off
the body. A fly whose body has moved away from spot is a directional trade, not the planned
at-the-money fly.

The user chose the rule directly, knowing strikes would no longer stay fixed at the signal:
"yes, plan the re-centering", then "1.0 point (Recommended)" and "Keep 09:45 quantity
(Recommended)". Approved 2026-12-15.

## Decision

- **When:** only while the entry has **nothing filled** (filled == 0).
- **Trigger:** |fresh XSP spot − body| ≥ **1.0 pt** (one strike), held on **3** consecutive
  1 s reads, with a **30 s** cooldown between re-centers. Settings:
  `XSP_FLY_RECENTER_DISTANCE` (1.0; 0 turns it off), `XSP_FLY_RECENTER_CONFIRM_SECONDS` (3),
  `XSP_FLY_RECENTER_COOLDOWN_SECONDS` (30). Only a fresh spot counts: a stale spot never
  triggers a re-center (pinned by a test). Re-centering to the nearest strike at a 1.0 pt
  distance leaves spot within 0.5 of the new body, so it can't flip back on the next tick.
- **What changes:** the body moves to the strike nearest the live spot, with the same
  `wing_width` and wing selection. The **quantity stays as sized** when the entry's first
  order was sent (the user's "Keep 09:45 quantity"; under ADR-0017 that is the 09:45
  sizing, re-picked live only while no order has been sent).
- **How (the ARCHITECT's four conditions, each tested in XSP's branch):**
  1. **Durable before POST:** the new legs and body are saved to the session before the
     first order on them, so a restart resolves and cancels the order actually resting, by
     its `tsys-` client id.
  2. **Frozen at the first fill:** cancel-confirm the resting combo and book any race fill;
     if anything filled, the re-center is abandoned and the entry keeps the filled strikes
     for the rest of the day. One day never has two fly shapes.
  3. **Same checks on the new legs:** freshness, `max_leg_spread`, the stub check and the
     signal's plausibility check (0 < mid credit < the wing width) pass before any order,
     on every try, re-centered legs included; a hold never prices the old legs.
  4. **No pricing off unstreamed strikes:** ±2 strikes around the live spot are
     re-subscribed every 15 s while unfilled; a strike outside that band is subscribed on
     demand and waits for a fresh quote.
- **Audit:** each re-center is kept in the session's `reconciliation["recenters"]` (time,
  old and new body, spot, the spot before this re-center, the seconds actually held, natural before and
  after) with one journal line. After a re-center, slippage and drift are measured
  against the new fly's mid. An alert fires
  after the 6th re-center in a day (chop).
- **Unchanged:** the natural price and holds of ADR-0017, the cutoffs (ADR-0018), stops,
  settlement and sizing.

## Consequences

- An unfilled entry stays close to at the money instead of drifting into a directional fly.
- Max loss per fly is (wing − credit) × 100 at the new body's credit; re-centering usually
  keeps the credit near the at-the-money value, so it tends to reduce the drift ADR-0017
  accepted. Each re-center's credit is logged.
- More requests on choppy mornings: each re-center is a cancel-confirm, a subscription and a
  new order, bounded by the 30 s cooldown.
- **Backtest:** the replay never re-centers (`replay()` forces `recenter_distance` = 0,
  pinned by a test), so live and backtest diverge on re-centered days.
- **Restart after a re-center:** the saved new legs let the restart find the order resting
  on the new strikes, cancel it by its `tsys-` id and end the day as failed before any
  fill, like any mid-entry restart once an order has been sent (XSP's test: a crash 8 s
  after a re-center).

## Where in the code

`backend/app/strategies/iron_fly/runner.py` (`_enter_combo`), `params.py` and
`backend/app/config.py` (`xsp_fly_recenter_distance`, `_confirm_seconds`,
`_cooldown_seconds`, validated ≥ 0), the feed subscription. Tests in #138 include: a
sustained 1-pt drift re-centers once; a sub-1-pt move or a 1 s spike never does; the
cooldown; distance 0 is off; a fill racing the cancel abandons the re-center; never after
a partial fill; new strikes without quotes wait and the old legs are never priced again; a
stubbed new book is held; a restart right after a re-center cancels the new-strike order.
