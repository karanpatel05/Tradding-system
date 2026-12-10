# ADR-0011: XSP stop close at the fresh mid; broker stop-limit unchanged

Status: **Accepted.** The user's final rule of 2026-12-08, relayed by the PM, built in #103
(merged 2026-12-09) and updated by the "complete iron fly" rule below. Earlier versions of this ADR (a trigger at
level − 0.25, then a limit never above the level) were **withdrawn** by the user the
same day and are not part of the decision. **The XSP entry price is superseded by
[ADR-0016](0016-natural-price-entries.md)** (the fresh natural credit, 2026-12-10); the
complete-iron-fly rule, the stop close and the broker stop-limit are unchanged.
Date: 2026-12-08 · Amends: ADR-0006 for the **app's** XSP stop close. The XSP broker
stop-limit's prices from ADR-0006 are unchanged. (SPY was removed by ADR-0013.)

## Context

Under ADR-0006 and #43, each XSP short leg has a resting Alpaca stop-limit:

- trigger = the stop level (1.5× entry) − $0.10;
- limit = the level + max($0.30, 10%).

The app's guarded backstop takes over with a capped, stepped limit, never a market
order. Alpaca triggers option stops on **trade prints**, and measured broker fills came
0.19–0.33 s after the triggering print, at +0.00 to +0.03 over the level (XSP session's
analysis, 2026-12-08).

## Decision

- **Broker stop-limit: unchanged.** It stays the primary, resting safety net: trigger at
  level − 0.10, limit as in ADR-0006. The stub-quote pause and resume, restart
  re-adoption and unknown-placement adoption are all unchanged.
- **The app's stop close** (when the app's stop condition is confirmed and the broker
  stop hasn't filled):
  1. cancel the broker stop and confirm it's terminal, booking any fill that raced the
     cancel (one closer at a time, as in #43);
  2. close at the **fresh mid every second until filled, with no price cap**;
  3. resend only on a change of at least 1¢ (the PM's rate guard), never PATCH;
  4. an XSP single leg at or above $3.00 rounds the mid **up** to the nickel.
- **Emergency exits are unchanged:** the kill switch, the daily-loss flatten and the
  pre-close flatten close immediately at the takeable price (the user: "Keep them
  immediate").
- **Every entry order is a complete iron fly** (the user, 2026-12-08: "ALWAY TRY TO FILL
  IRON FLY IN ONE SINGLE ORDER, QUANTITY CAN BE IN SEPERATE ORDER, BUT EVERTYHING IT
  SHOULD BE FILLED AS IRON FLY"; built in #103):
  - each XSP entry order is a single 4-leg combo and never a leg-in, and the quantity
    may be split across several combo orders;
  - flies that have filled get their stops and loss checks at once, while the remainder
    keeps working at the mid until 15:00 (this fixes CODE REVIEWER's B1: filled flies
    unprotected for hours);
  - **consequence:** a live XSP entry can't leave unpaired legs, so the completion rule
    below applies only to the `_enter_legged` fallback (an executor without combo
    support), and unpaired legs on live XSP can come only from a restart mid-entry.
- **An unpaired entry is completed, not unwound** (the user, 2026-12-08: "try to fill
  all legs at mid price for another 5 times than market order"). When an entry ends with
  legs that don't pair up, the app sends the **missing** legs:
  - 5 tries at the fresh mid, 1 s each;
  - then a marketable limit at the takeable price. That acts as the user's "market
    order", since XSP market orders stay barred.

  The over-fill halt stays: the app never holds more than the sized quantity. As with
  late entries (ADR-0010), the quantity isn't re-cut, so a completed fly's maximum loss
  may exceed the sizing (accepted by the user).
  - **The window:** 5 × mid at 1 s, then marketable until **60 s after the completion
    started** (the existing `_unwind` window). Then unwind and halt at the takeable
    price, with an alert. This replaces CODE REVIEWER's N1 default ("a short's unwind
    stays marketable").
  - **Where it applies.** The live XSP entry is a 4-leg combo (`_enter_combo`): it fills
    atomically, partials come in whole flies, and the remainder keeps working at the mid
    under ADR-0010's final rule. So in process, unpaired legs arise only on the
    `_enter_legged` fallback, which is used only by an executor without combo support.
    Completion applies there.
  - **Not on resume after a restart** (**decided by the PM, 2026-12-08; user informed**;
    CODE REVIEWER, R1). Unpaired
    legs found by `_resume_entry` after a restart mid-entry keep today's behaviour:
    unwind at the takeable price, never re-enter, with an alert. That matches
    `_resume_entry`'s "never re-enters" and the restart line in ADR-0010. After a
    restart the signal context and quotes are hours old, and the earlier order has only
    just been reconciled. If the user ever asks for completion on resume, it must run
    only after the restart check confirms no working order is resting at Alpaca.
- **The user's answers to the earlier open questions (2026-12-08):**
  - Q1, the kill switch and the flattens: "Keep them immediate" (marketable);
  - Q2, a partial entry: complete the missing legs, as above (in process only; on
    resume the unwind stays, decided by the PM);
  - Q3, the nickel tick: "Round up to next nickel" for XSP single-option closes at or
    above $3.00.

## Consequences

- **Accepted: a mid-only stop close may take longer to fill in a fast market.** There is
  no cap and no step toward the touch, so in a market running away from the short the
  close can trail the price, and the loss can exceed the stop.
- **No resting broker stop while the app chases the mid** (flagged by the ARCHITECT).
  Before its own close, the app cancels the broker stop (one closer at a time), so from
  that moment the leg's only protection is the app's mid order. If the app, its quote
  feed or the machine stalls then, nothing rests at the broker. In practice the broker
  stop usually fills first: on 12-04 and 12-08 it filled 1.6 s and 1.0 s before the
  backstop even decided, so the app's close mainly matters when the broker stop was
  paused for a stub quote, rejected, expired or skipped. The user accepted the mid-only
  close knowing the broker stop stays as the safety net; this gap is recorded so it can
  be measured.
- **Completing at the mid first leaves the position unbalanced for about 5 s.** If the
  missing leg is a long wing, the short is uncovered (naked) until it fills. The user
  accepted this with "5 times then market order". The over-fill halt still caps the
  quantity.
- The wing still bounds the fly's worst case once the position is complete (defined
  risk).

## Where in the code (planned, XSP session)

- `backend/app/strategies/iron_fly/runner.py`: the stop-close path (`kind == "stop"` in
  `_close_qty`) moves from `L.stop_close_limit` to a fresh-mid loop. The rate guard and
  the nickel rounding live there. `L.marketable_limit` stays for the emergency kinds
  (the kill switch and the daily-loss and pre-close flattens), and for the fallback
  unwind.
- `runner._enter_legged` (and `_enter_combo`, where it's harmless because combos fill
  atomically): an unpaired entry completes its missing legs (5 × fresh mid at 1 s,
  cancel-confirm, then a marketable limit until 60 s), and falls back to `_unwind` if
  that doesn't fill. **`_resume_entry` is not a completion site:** after a restart it
  keeps today's unwind at the takeable price and never re-enters (decided by the PM).
- The broker stop prices (`_broker_stop_prices`, `xsp_fly_broker_stop_offset`) don't
  change.
- `tests/test_xsp_broker_stops.py`:
  - the app close cancels the broker stop first;
  - the mid is re-read every 1 s, and the order resent only on a change of at least 1¢;
  - nickel rounding goes up;
  - the emergency kinds stay marketable;
  - an unpaired in-process entry completes its missing legs (5 mid tries, then
    marketable until 60 s), never over the sized quantity, with the over-fill halt kept;
  - `_resume_entry` still unwinds, never re-enters;
  - a racing broker fill is booked, never double-closed.
