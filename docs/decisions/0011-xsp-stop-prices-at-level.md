# ADR-0011: XSP stop prices: never fill above the stop level

Status: **Approved, not built.** The user decided on 2026-12-08, relayed by the PM. The XSP
session builds it as a separate PR. The user first chose a trigger at level − 0.25, then,
after seeing the print-noise risk, "Use −0.10 trigger": the trigger is unchanged.
Date: 2026-12-08 · Supersedes: the **XSP limit** prices in ADR-0006 (the limit or capped
close at level + max(0.30, 10%)). The trigger at level − 0.10 is unchanged. SPY
(archived) is unchanged.

## Context

Under ADR-0006, each XSP short leg's Alpaca stop-limit triggers at the stop level
(1.5× entry) − $0.10, with its limit at the level + max($0.30, 10%). The app's
backstop closes with the same capped, stepped limit. Measured on 3 days, broker stops
filled 0.19–0.33 s after the triggering print, at +0.00 to +0.03 over the level. Alpaca
triggers option stops on **trade prints**, not the ask (XSP session's analysis,
2026-12-08).

## Decision

- **Broker stop-limit:**
  - trigger = stop level − **0.10** (unchanged from ADR-0006);
  - limit = **the stop level** (or a few cents below it), **never above it**;
  - both rounded down on XSP's tick ($0.01 below $3.00, $0.05 from $3.00).
- **App backstop:** its close limit is also capped at the stop level. It still never
  sends a market order on XSP.
- **Scope of the level cap: the stop path only.** The cap applies to the broker
  stop-limit and to the backstop's stop close (`kind == "stop"` in `runner._close_qty`).
  The daily-loss flatten, the kill switch and manual closes keep their marketable limits
  (`L.marketable_limit`), so an emergency close can still close a leg trading above the
  level. Until the PM decides the open questions below, the kill switch and the flattens
  stay marketable: that is the build's default.
- **Every app-sent XSP order uses the mid rule** (the user, 2026-12-08: "all xsp orders
  should retry to fill on new mid prices every sec for 5 times"). This covers the
  backstop close and the entry unwind:
  - 5 tries at the fresh mid, 1 s each;
  - then + 0.01, then + 0.02 for a buy-to-close (− for a sell);
  - **never above the stop price** for a short's close.

  Every resend is cancel-confirm, with no PATCH. The broker stop-limit itself is a
  resting order and isn't re-priced. The 4-leg **combo entry** is unaffected by the tick
  question below: multi-leg XSP orders trade in pennies (#36; a penny combo filled on
  Alpaca paper).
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
- **Open questions for the PM or the user.** Until they're decided, the mid rule for
  app-sent closes ships only where the answer doesn't matter; the build's defaults are
  listed with each.
  1. **The kill switch and the daily-loss and pre-close flattens.** Do they follow the
     mid rule? They are emergency closes, which today use marketable limits.
     *Recommended and default: stay marketable*, because 5 s at the mid in an emergency
     adds risk.
  2. **The entry unwind's short leg is uncovered** (CODE REVIEWER, N1). `_unwind`
     closes legs that don't pair up, including the excess short body (runner.py, "excess
     short body first", also from `_resume_entry` after a restart mid-entry). It allows
     60 s, then `_fatal` halts the strategy **with the leg still open**. In a moving
     market the mid rule could leave a naked short open past those 60 s, and "never
     above the stop price" has no meaning here, because no stop level exists yet
     mid-entry. *Recommended and default:* an unwind of a short stays marketable, or at
     least goes marketable after the 7 mid tries and well inside the 60 s. An unwind of
     an excess long wing may use the mid rule, since a lone long has defined risk. If
     an unwind still doesn't fill, today's behaviour stands: the strategy halts with the
     leg open and alerts.
  3. **XSP's $0.05 tick from $3.00** (CODE REVIEWER, N2). A single XSP option at or
     above $3.00 trades in nickels, so mid, + 0.01 and + 0.02 can't be represented.
     Rounding a close debit down, as ADR-0010 does for QQQ, would put every nickel close
     at or below the mid (a mid of 3.12 is sent as 3.10, and 3.14 still rounds to 3.10),
     so many stop and unwind closes above $3 would never fill. Options:
     - (a) the nickel at or below min(mid + step, the level): never pays more than the
       rule allows, but may never fill;
     - (b) the nickel at or above mid + step, capped at the level where one exists: can
       pay up to 0.04 more than the user's 0.02.

     *Recommended:* (b), capped at the level, because an unfilled short close is the
     bigger risk. It exceeds the user's 0.02 cap by up to 0.04 on nickel-priced legs,
     so it needs the user's or PM's yes. *Default until then:* closes of legs priced at
     or above $3.00 keep today's capped stop-close limit (with the new level cap), not
     the mid rule.
- **The backstop rarely fills on its own.** It acts once the ask is at or over the
  level, confirmed 1 s later, and its limit can't exceed the level. In a moving market it
  will often rest unfilled. Its remaining job is to close a leg that comes back to the
  level, and to take over if the broker stop is rejected or cancelled.
- **Some stops that filled before would now rest.** Of the 3 measured broker fills, 2
  were above the level (+0.01 and +0.03) and couldn't have filled with a limit at the
  level. On 12-07 the put was 2.64 / 3.00 at the trigger (level 2.75): the ask was
  already above the level, and the fill was 2.76, so a 2.75 limit would have rested.
  The trigger fires on a print but the buy fills against the ask, so with a wide spread
  at the trigger, the order rests until the ask comes back to the level. With the
  trigger only 0.10 below the level, the limit is just 0.10 above the triggering print,
  so this will be common. Fills in under a second are expected only when the spread is
  tight at the trigger.

## Where in the code (planned, XSP session)

- The trigger offset (`xsp_fly_broker_stop_offset`, default 0.10) doesn't change.
- `runner._broker_stop_prices`: the limit becomes the level, rounded down on its tick,
  instead of the level + max(0.30, 10%).
- **The backstop's stop close:** `logic.stop_close_limit` today computes
  min(ask + through, base + max(0.30, 10% × base) × (attempt + 1)), where base is the
  mid, or the bid on a stub quote. That is relative to the touch, not to the level. The
  build adds a level bound, min(existing, level rounded down on its tick), plus the mid
  retry rule above.
- `tests/test_xsp_broker_stops.py`: trigger and limit prices on both tick regimes, a
  limit never above the level, and a backstop capped at the level.
